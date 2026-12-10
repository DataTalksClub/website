import json
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.mail import jobs as mail_jobs
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient
from community_base.testing import FakeRelay
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from accounts_ext.models import IdentityState
from core.models import MailTemplatePublication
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

    def test_aggregate_preview_and_approved_enqueue_retry(self):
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
        self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())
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
        self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())
        # The operator may paste the digest with the quotes or spaces around it.
        with patch.dict("os.environ", {APPROVAL_ENV: f'  "{preview["batch_digest"]}"  '}):
            for expected in (1, 0):
                out = StringIO()
                call_command("slack_pending_reminder", cutoff=cutoff, enqueue=True, stdout=out)
                self.assertEqual(
                    json.loads(out.getvalue()),
                    {
                        "recorded": expected,
                        "already_recorded": 1 - expected,
                        "no_longer_eligible": 0,
                    },
                )
        delivery = EmailDelivery.objects.get(purpose=PURPOSE)
        self.assertEqual(delivery.idempotency_key, f"{PURPOSE}:{application.public_id}")
        self.assertEqual(delivery.recipient_user, application.user)
        self.assertEqual(delivery.recipient_email, application.user.email)
        self.assertEqual(delivery.category, "account")
        self.assertEqual(delivery.template_version, 3)
        self.assertEqual(delivery.context_data, {"request_url": pending_reminder.request_url()})
        self.assertIsNotNone(delivery.job_id)

    def test_a_changed_audience_refuses_the_whole_batch(self):
        self.application("pending")
        cutoff = timezone.now()
        approved = self.approved_digest(cutoff)
        self.publish()
        # Anything that moves the audience since the approval: here one more
        # eligible request inside the cutoff.
        late = self.application("late")
        Application.objects.filter(pk=late.pk).update(created_at=cutoff - timedelta(days=1))
        with (
            self.assertRaisesMessage(pending_reminder.BatchChanged, "no longer matches"),
        ):
            pending_reminder.enqueue(cutoff, approved)
        self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())

    def test_an_unpublished_template_blocks_enqueue(self):
        self.application("pending")
        cutoff = timezone.now()
        out = StringIO()
        call_command("slack_pending_reminder", cutoff=cutoff.isoformat(), stdout=out)
        self.assertIsNone(json.loads(out.getvalue())["template_version"])
        with self.assertRaisesMessage(pending_reminder.BatchChanged, "no longer matches"):
            pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))
        self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())

    def test_each_request_is_checked_again_when_it_is_queued(self):
        cases = {
            "vouched": lambda application: Decision.objects.create(
                application=application, action="vouch"
            ),
            "sponsored": lambda application: Application.objects.filter(pk=application.pk).update(
                sponsor=Membership.objects.create(
                    user=self.application("sponsor").user, slack_user_id="USPONSOR"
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
                application = self.application(label)
                # Approved while the request was eligible, as a real batch is.
                batch = pending_reminder.snapshot(timezone.now())
                self.assertIn(application.public_id, batch.public_ids)
                change(application)
                self.assertEqual(
                    pending_reminder.queue_one(batch, application.public_id), "no_longer_eligible"
                )
                self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())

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

    def test_global_transactional_dry_run_does_not_consume_the_campaign_key(self):
        self.application("transactional-dry-run")
        self.publish()
        cutoff = timezone.now()
        with (
            patch("course_management.mail_preferences.get_bool_setting", return_value=True),
            self.assertRaisesMessage(pending_reminder.BatchChanged, "in dry-run mode"),
        ):
            pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))
        self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())

    def test_delivery_uses_transactional_relay_with_the_campaign_key(self):
        application = self.application("relay-controlled")
        self.publish()
        cutoff = timezone.now()
        pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))
        delivery = EmailDelivery.objects.get(purpose=PURPOSE)
        transport = FakeRelay()
        relay = RelayMailClient("https://relay.invalid", "relay-test-key", transport=transport)
        with (
            override_settings(COMMUNITY_BASE={**settings.COMMUNITY_BASE, "MAIL_BACKEND": "relay"}),
            patch("community_base.mail.backends.relay.configured_client", return_value=relay),
        ):
            mail_jobs.deliver(None, {"delivery_id": str(delivery.pk)})
            # A retry of the same job replays the same key at Relay.
            mail_jobs.deliver(None, {"delivery_id": str(delivery.pk)})
        requests = [
            call for call in transport.calls if call.url.endswith("/api/transactional/send")
        ]
        self.assertEqual(len(requests), 2)
        for request in requests:
            payload = request.kwargs["json"]
            self.assertEqual(payload["template_key"], PURPOSE)
            self.assertEqual(
                payload["idempotency_key"], pending_reminder.delivery_key(application.public_id)
            )
            # The purpose context plus the built-ins every mail gets, and
            # nothing about this applicant: no vouch link, no invitation.
            self.assertEqual(payload["context"]["request_url"], pending_reminder.request_url())
            self.assertEqual(
                set(payload["context"]), {"request_url", "user_name", "site_name", "site_url"}
            )
            self.assertNotIn(str(application.vouch_key), str(payload))
        self.assertEqual(
            EmailDelivery.objects.get(pk=delivery.pk).state, EmailDelivery.State.PROVIDER_ACCEPTED
        )

    def test_readback_reports_the_campaign_as_counts_only(self):
        application = self.application("pending")
        self.publish()
        cutoff = timezone.now()
        pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))
        delivery = EmailDelivery.objects.get(purpose=PURPOSE)
        EmailDelivery.objects.filter(pk=delivery.pk).update(
            state=EmailDelivery.State.SUPPRESSED, reason_code="synthetic"
        )
        # Another purpose's mail is not this campaign's.
        EmailDelivery.objects.create(
            idempotency_key="other-purpose:1",
            purpose="course-registered",
            template_key="course-registered",
            recipient_email=application.user.email,
            context_hash="0" * 64,
        )
        out = StringIO()
        call_command("slack_pending_reminder", readback=True, stdout=out)
        self.assertEqual(
            json.loads(out.getvalue()),
            {"deliveries": 1, "states": {"suppressed:synthetic": 1}},
        )
        for private in (application.user.email, str(application.public_id), "@"):
            self.assertNotIn(private, out.getvalue())
        for arguments in ({"cutoff": timezone.now().isoformat()}, {"enqueue": True}):
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesMessage(CommandError, "takes no --cutoff"),
            ):
                call_command("slack_pending_reminder", readback=True, **arguments)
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
