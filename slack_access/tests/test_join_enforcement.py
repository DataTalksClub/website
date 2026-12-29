"""#670 W4b: Moderator enforcement, the confirmed result before one email, and appeals.

Every test talks to an in-memory fake Moderator through the real HTTP client
(``requests.request`` is replaced), so the client, the durable jobs and the
periodic read-back run as in production, without the network.
"""

import json
import logging
import re
from datetime import timedelta
from typing import Any
from unittest import mock

from allauth.account.models import EmailAddress
from community_base.jobs.models import JobIntent
from community_base.mail.backends.memory import MemoryMessage
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from courses.models.learner_profile import LearnerProfile
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access import appeals, enforcement, moderator, services
from slack_access.models import (
    Application,
    InvitationEdge,
    JoinFlowAppeal,
    LinkedInEvidence,
    MemberJoinEvent,
    Membership,
    RosterMember,
)

WORKSPACE = "TSYNTH01"
CALLBACK = "/api/slack/member-joined"
MOD_URL = "https://mod.example.test"
MOD_TOKEN = "synthetic-moderator-token-0123456789"
CONFIGURED = {
    "MOD_API_URL": MOD_URL,
    "MOD_API_TOKEN": MOD_TOKEN,
    "SLACK_WORKSPACE_ID": WORKSPACE,
    "SLACK_MONITOR_TOKEN": "",
}
POST_URL = "https://www.linkedin.com/posts/synthetic-person_dtc-activity-7100000000000000000-abcd"
ITEM_PATH = re.compile(r"/api/v1/join-flow-bans/(join-[0-9a-f]{64})(/reinstate)?\Z")


def _permission(codename):
    return Permission.objects.get(content_type__app_label="slack_access", codename=codename)


class FakeResponse:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data

    def json(self):
        return self._data


class FakeModerator:
    """The documented ``/api/v1/join-flow-bans*`` contract, in memory."""

    def __init__(self):
        self.items: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, Any, dict]] = []
        self.forced: list[int] = []

    def count(self, method, suffix=""):
        return sum(1 for m, path, _, _ in self.calls if m == method and path.endswith(suffix))

    def __call__(self, method, url, *, headers, json=None, timeout=None, allow_redirects=True):
        assert allow_redirects is False and timeout
        assert url.startswith(MOD_URL)
        path = url[len(MOD_URL) :]
        self.calls.append((method, path, json, dict(headers)))
        if headers.get("Authorization") != f"Bearer {MOD_TOKEN}":
            return FakeResponse(401, {})
        if self.forced:
            return FakeResponse(self.forced.pop(0), {})
        if method == "POST" and path == "/api/v1/join-flow-bans":
            item_id = moderator.item_id(json["workspace_id"], json["slack_user_id"])
            created = item_id not in self.items
            self.items.setdefault(
                item_id,
                {
                    "id": item_id,
                    "kind": "join_flow",
                    "workspace_id": json["workspace_id"],
                    "slack_user_id": json["slack_user_id"],
                    "website_ref": json["website_ref"],
                    "recorded_at": "2026-12-10T10:00:00+00:00",
                    "state": "pending",
                    "resolution": None,
                    "resolved_at": None,
                    "slack_status": None,
                    "slack_checked_at": None,
                    "reinstatement": None,
                },
            )
            return FakeResponse(
                201 if created else 200, {**self.items[item_id], "created": created}
            )
        match = ITEM_PATH.fullmatch(path)
        if match is None or match.group(1) not in self.items:
            return FakeResponse(404, {})
        item = self.items[match.group(1)]
        if method == "GET" and not match.group(2):
            return FakeResponse(200, dict(item))
        if method == "POST" and match.group(2):
            created = item["reinstatement"] is None
            if created:
                item["reinstatement"] = {
                    "state": "requested",
                    "requested_at": "2026-12-10T12:00:00+00:00",
                    "appeal_ref": json.get("appeal_ref"),
                    "completed_at": None,
                }
            return FakeResponse(201 if created else 200, {**item, "created": created})
        return FakeResponse(405, {})

    def only(self):
        assert len(self.items) == 1
        return next(iter(self.items))

    def deactivate(self, item_id=None):
        self.items[item_id or self.only()].update(
            state="resolved",
            resolution="deactivated",
            slack_status="deactivated",
            slack_checked_at="2026-12-10T11:00:00+00:00",
        )

    def reactivate(self, item_id=None):
        item = self.items[item_id or self.only()]
        item["slack_status"] = "active"
        item["reinstatement"]["state"] = "reactivated"


@override_settings(**CONFIGURED)
class EnforcementBase(TestCase):
    def setUp(self):
        self.fake = FakeModerator()
        patcher = mock.patch("slack_access.moderator.requests.request", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch("slack_access.moderator.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.token = self._callback_token()
        self.counter = 0
        self.staff = self.person("appeal-reviewer", staff=True)
        self.staff.user_permissions.add(_permission("review_applications"))

    # --- helpers -------------------------------------------------------------

    def _callback_token(self):
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic join callback",
            identity_snapshot="service:synthetic-w4b-callback",
        )
        principal.permissions.add(_permission("ingest_member_joins"))
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic join token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=["slack.member_joins.ingest"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        return token.raw

    def person(self, name, *, staff=False, verified=True):
        user = get_user_model().objects.create_user(
            username=name, email=f"dev+{name}@dtcdev.click", is_staff=staff
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def report(self, *, email=None, slack_user_id=None, event_id=None, at=None):
        self.counter += 1
        return {
            "workspace_id": WORKSPACE,
            "slack_user_id": slack_user_id or f"UJOINW4B{self.counter:03d}",
            "event_id": event_id or f"EvW4b{self.counter:06d}",
            "event_time": str(int((at or timezone.now()).timestamp()) + 1),
            "email": email,
        }

    def post(self, body):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                CALLBACK,
                data=json.dumps(body),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
            )

    def join(self, **report):
        response = self.post(self.report(**report))
        self.assertIn(response.status_code, (200, 201), response.content)
        return response.json(), MemberJoinEvent.objects.get(pk=response.json()["join_id"])

    def sync(self):
        with self.captureOnCommitCallbacks(execute=True):
            return enforcement.sync()

    def suspensions(self):
        return EmailDelivery.objects.filter(template_key=enforcement.PURPOSE_SUSPENDED)

    def suspended(self, name="w4b-joiner", *, with_request=True):
        """An enforced outside-flow join, confirmed deactivated: one email sent."""

        user = self.person(name)
        if with_request:
            services.apply(user)
        _, join = self.join(email=user.email)
        join.refresh_from_db()
        self.fake.deactivate(join.moderator_id)
        self.sync()
        join.refresh_from_db()
        self.assertEqual(join.suspension, MemberJoinEvent.Suspension.SUSPENDED)
        return user, join


class ModeratorClientTests(EnforcementBase):
    def test_unconfigured_or_insecure_settings_fail_closed(self):
        for overrides in (
            {"MOD_API_URL": "", "MOD_API_TOKEN": MOD_TOKEN},
            {"MOD_API_URL": MOD_URL, "MOD_API_TOKEN": ""},
            {"MOD_API_URL": "http://mod.example.test", "MOD_API_TOKEN": MOD_TOKEN},
            {"MOD_API_URL": "https://user:pw@mod.example.test", "MOD_API_TOKEN": MOD_TOKEN},
            {"MOD_API_URL": MOD_URL, "MOD_API_TOKEN": "has space"},
        ):
            with self.subTest(overrides=overrides), override_settings(**overrides):
                self.assertFalse(moderator.configured())
                self.assertFalse(enforcement.connected())
                with self.assertRaises(moderator.ModeratorNotConfigured):
                    moderator.ModeratorClient()
        self.assertTrue(moderator.configured())

    def test_bounded_retry_on_503_then_unavailable_and_the_token_never_leaks(self):
        client = moderator.ModeratorClient()
        self.fake.forced = [503, 503, 503, 503]
        with self.assertRaises(moderator.ModeratorUnavailable) as raised:
            client.item(moderator.item_id(WORKSPACE, "UJOINW4B999"))
        self.assertEqual(len(self.fake.calls), moderator.ATTEMPTS)
        self.assertNotIn(MOD_TOKEN, str(raised.exception))
        self.assertNotIn(MOD_TOKEN, repr(client))
        # A 503 followed by success is retried transparently.
        self.fake.forced = [503]
        item = client.enqueue(
            workspace_id=WORKSPACE,
            slack_user_id="UJOINW4B998",
            website_ref="dtc-join-1",
            evidence={},
        )
        self.assertEqual(item["id"], moderator.item_id(WORKSPACE, "UJOINW4B998"))

    def test_permanent_answers_and_evidence_rules(self):
        client = moderator.ModeratorClient()
        self.fake.forced = [422]
        with self.assertRaises(moderator.ModeratorRejected) as raised:
            client.enqueue(
                workspace_id=WORKSPACE,
                slack_user_id="UJOINW4B997",
                website_ref="dtc-join-2",
                evidence={},
            )
        self.assertEqual(raised.exception.code, "protected_member")
        with self.assertRaises(ValueError):
            moderator.clean_evidence({"note": "someone@example.com"})
        with self.assertRaises(ValueError):
            moderator.clean_evidence({"nested": {"a": 1}})
        with self.assertRaises(ValueError):
            client.enqueue(
                workspace_id=WORKSPACE, slack_user_id="U1", website_ref="a@b", evidence={}
            )
        with self.assertRaises(ValueError):
            client.item("../admin")


class EnqueueTests(EnforcementBase):
    def test_one_item_per_member_across_duplicate_and_delayed_events(self):
        user = self.person("w4b-dup")
        since = timezone.now()
        body, join = self.join(email=user.email, slack_user_id="UJOINW4B100", event_id="EvW4bA")
        self.assertEqual(body["ban_status"], "enqueued")
        join.refresh_from_db()
        self.assertEqual(join.moderator_id, moderator.item_id(WORKSPACE, "UJOINW4B100"))
        self.assertEqual(join.suspension, MemberJoinEvent.Suspension.REQUESTED)
        self.assertEqual(self.fake.count("POST", "/join-flow-bans"), 1)
        wake = EmailDelivery.objects.get(template_key=enforcement.PURPOSE_ORIN_BAN_REQUEST)
        self.assertEqual(wake.recipient_email, "orin@dtcdev.click")
        self.assertEqual(wake.sender_id, settings.OPS_ALERT_RELAY_SENDER_ID)
        self.assertEqual(wake.context_data, {"request_id": join.moderator_id})
        self.assertIsNotNone(wake.job_id)
        self.assertLess(wake.created_at - join.received_at, timedelta(minutes=2))
        # The same event, a different event for the same member, and a delayed one.
        for event_id, at in (
            ("EvW4bA", None),
            ("EvW4bB", None),
            ("EvW4bC", since + timedelta(seconds=30)),
        ):
            response = self.post(
                self.report(email=user.email, slack_user_id="UJOINW4B100", event_id=event_id, at=at)
            )
            self.assertEqual(response.status_code, 200)
        enforcement.request_item(join.pk)  # A re-run job is a no-op.
        self.sync()
        self.assertEqual(self.fake.count("POST", "/join-flow-bans"), 1)
        self.assertEqual(JobIntent.objects.filter(handler=enforcement.ENQUEUE_HANDLER).count(), 1)
        self.assertEqual(MemberJoinEvent.objects.count(), 1)
        self.assertEqual(
            EmailDelivery.objects.filter(template_key=enforcement.PURPOSE_ORIN_BAN_REQUEST).count(),
            1,
        )

    def test_unavailable_moderator_retries_through_the_job_and_the_sync(self):
        user = self.person("w4b-retry")
        self.fake.forced = [503] * moderator.ATTEMPTS
        _, join = self.join(email=user.email)
        join.refresh_from_db()
        self.assertEqual((join.moderator_id, join.moderator_error), ("", "unavailable"))
        intent = JobIntent.objects.get(handler=enforcement.ENQUEUE_HANDLER)
        self.assertEqual(intent.status, JobIntent.Status.FAILED)
        self.assertEqual(intent.last_error, "moderator_unavailable")
        # Too early for the sync to compete with the job's own retry.
        self.sync()
        self.assertEqual(self.fake.count("POST", "/join-flow-bans"), moderator.ATTEMPTS)
        MemberJoinEvent.objects.filter(pk=join.pk).update(
            enforcement_requested_at=timezone.now() - timedelta(hours=1)
        )
        with mock.patch("slack_access.enforcement.client_from_settings") as slack_client:
            slack_client.return_value.member_status.return_value = "active"
            self.assertEqual(self.sync()["enqueued"], 1)
        join.refresh_from_db()
        self.assertTrue(join.moderator_id)
        self.assertEqual(join.moderator_error, "")
        self.assertEqual(join.slack_status, "active")

    def test_protected_member_is_recorded_and_never_retried(self):
        user = self.person("w4b-protected")
        self.fake.forced = [422]
        _, join = self.join(email=user.email)
        join.refresh_from_db()
        self.assertEqual(join.moderator_error, "protected_member")
        MemberJoinEvent.objects.filter(pk=join.pk).update(
            enforcement_requested_at=timezone.now() - timedelta(hours=1)
        )
        self.sync()
        self.assertEqual(self.fake.count("POST", "/join-flow-bans"), 1)
        self.assertFalse(self.suspensions().exists())

    def test_missing_queue_configuration_preserves_the_request(self):
        with override_settings(MOD_API_URL="", MOD_API_TOKEN=""):
            body, join = self.join(email=self.person("w4b-unconfigured").email)
            join.refresh_from_db()
            self.assertEqual(body["ban_status"], "enqueued")
            self.assertEqual(join.moderator_error, "not_configured")
            self.assertFalse(join.moderator_id)
            self.assertTrue(JobIntent.objects.filter(handler=enforcement.ENQUEUE_HANDLER).exists())
        self.assertEqual(self.fake.calls, [])

    def test_approval_recorded_after_ingestion_stops_retry_before_submission(self):
        user = self.person("w4b-approved-during-retry")
        with override_settings(MOD_API_URL="", MOD_API_TOKEN=""):
            _, join = self.join(email=user.email)
        Application.objects.create(
            user=user, state=Application.State.APPROVED, approved_at=timezone.now()
        )
        self.assertEqual(enforcement.request_item(join.pk), "approved_member")
        join.refresh_from_db()
        self.assertEqual(join.moderator_error, "approved_member")
        self.assertEqual(self.fake.calls, [])

    def test_approved_join_never_reaches_moderator(self):
        user = self.person("w4b-approved")
        Application.objects.create(
            user=user,
            state=Application.State.APPROVED,
            approved_at=timezone.now() - timedelta(minutes=2),
        )
        body, _ = self.join(email=user.email)
        self.assertEqual(body["classification"], "website_approved")
        self.assertEqual(body["ban_status"], "not_applicable")
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(
            EmailDelivery.objects.filter(template_key=enforcement.PURPOSE_ORIN_BAN_REQUEST).exists()
        )


class ConfirmationTests(EnforcementBase):
    @override_settings(SLACK_MONITOR_TOKEN="synthetic-monitor-token")
    @mock.patch("slack_access.slack_api.requests.post")
    def test_sent_queue_item_is_checked_in_slack_and_confirmed_on_a_later_poll(self, slack_post):
        _, join = self.join(email="unapproved@example.invalid")
        item = self.fake.items[self.fake.only()]
        item["state"] = "sent"
        member = {"id": join.slack_user_id, "team_id": join.workspace_id, "deleted": False}
        slack_post.return_value = FakeResponse(200, {"ok": True, "user": member})

        self.sync()
        join.refresh_from_db()
        self.assertEqual(join.slack_status, "active")
        self.assertIsNotNone(join.slack_checked_at)
        self.assertIsNone(join.deactivation_confirmed_at)
        slack_post.assert_called_once_with(
            "https://slack.com/api/users.info",
            headers={"Authorization": "Bearer synthetic-monitor-token"},
            data={"user": join.slack_user_id},
            timeout=(3, 5),
            allow_redirects=False,
        )

        member["deleted"] = True  # Simulate the operator's separate Slack admin action.
        for _ in range(2):
            self.sync()
        join.refresh_from_db()
        self.assertEqual(join.slack_status, "deactivated")
        self.assertEqual(join.suspension, MemberJoinEvent.Suspension.SUSPENDED)
        self.assertIsNotNone(join.deactivation_confirmed_at)
        self.assertEqual(slack_post.call_count, 2)
        self.assertIsNone(item["slack_checked_at"])

    def test_moderator_unix_slack_check_timestamp_is_persisted(self):
        _, join = self.join(email="unapproved@example.invalid")
        self.fake.deactivate()
        checked_at = timezone.now()
        self.fake.items[self.fake.only()]["slack_checked_at"] = checked_at.timestamp()

        self.sync()
        join.refresh_from_db()
        self.assertEqual(join.slack_checked_at, checked_at)
        self.assertIsNotNone(join.deactivation_confirmed_at)

    @override_settings(SLACK_MONITOR_TOKEN="synthetic-monitor-token")
    @mock.patch("slack_access.slack_api.requests.post")
    def test_failed_slack_check_alerts_and_retries_without_faking_confirmation(self, slack_post):
        _, join = self.join(email="unapproved@example.invalid")
        MemberJoinEvent.objects.filter(pk=join.pk).update(
            enforcement_requested_at=timezone.now()
            - enforcement.BAN_ALERT_AFTER
            - timedelta(seconds=1)
        )
        slack_post.return_value = FakeResponse(200, {"ok": False, "error": "missing_scope"})
        with mock.patch("slack_access.enforcement.queue_ops_alert") as queue:
            enforcement.run_sync(mock.Mock(), {})
        join.refresh_from_db()
        self.assertEqual(join.moderator_error, "slack_check_failed")
        self.assertIsNotNone(join.last_polled_at)
        self.assertIsNone(join.slack_checked_at)
        self.assertIsNone(join.deactivation_confirmed_at)
        self.assertEqual(queue.call_count, 2)
        self.assertIn("slack_check_failed", queue.call_args.args[1]["alert_summary"])

        slack_post.return_value = FakeResponse(
            200,
            {
                "ok": True,
                "user": {"id": join.slack_user_id, "team_id": join.workspace_id, "deleted": True},
            },
        )
        self.sync()
        join.refresh_from_db()
        self.assertEqual(join.moderator_error, "")
        self.assertIsNotNone(join.deactivation_confirmed_at)

    @override_settings(OPS_ALERT_EMAIL="dev@dtcdev.click")
    def test_overdue_ban_alerts_once_per_recipient_then_clears(self):
        from community_base.jobs.registry import JobContext

        _, join = self.join(email="unapproved@example.invalid")
        queued_at = timezone.now() - enforcement.BAN_ALERT_AFTER
        MemberJoinEvent.objects.filter(pk=join.pk).update(enforcement_requested_at=queued_at)
        alerts = EmailDelivery.objects.filter(purpose="ops-alert")
        enforcement.alert_overdue_bans(now=queued_at + enforcement.BAN_ALERT_AFTER)
        self.assertFalse(alerts.exists())

        past_threshold = queued_at + enforcement.BAN_ALERT_AFTER + timedelta(seconds=1)
        context = mock.Mock(spec=JobContext)
        delivered: list[MemoryMessage] = []
        with (
            mock.patch("slack_access.enforcement.timezone.now", return_value=past_threshold),
            mock.patch("community_base.mail.backends.memory.outbox", delivered),
            self.captureOnCommitCallbacks(execute=True),
        ):
            enforcement.run_sync(context, {})
            enforcement.run_sync(context, {})
        self.assertCountEqual(
            [message.recipient_email for message in delivered],
            ["dev@dtcdev.click", "alexey@datatalks.club"],
        )
        self.assertCountEqual(
            alerts.values_list("recipient_email", flat=True),
            ["dev@dtcdev.click", "alexey@datatalks.club"],
        )
        self.assertFalse(
            alerts.exclude(
                sender_id="ops-alerts", state=EmailDelivery.State.PROVIDER_ACCEPTED
            ).exists()
        )
        self.assertTrue(
            all(f"website join {join.pk}." in row.context_data["alert_summary"] for row in alerts)
        )

        self.fake.deactivate()
        enforcement.run_sync(context, {})
        join.refresh_from_db()
        self.assertIsNotNone(join.deactivation_confirmed_at)
        with mock.patch("slack_access.enforcement.queue_ops_alert") as queue:
            enforcement.alert_overdue_bans(now=past_threshold + timedelta(hours=1))
        queue.assert_not_called()
        self.assertEqual(alerts.count(), 2)

    def test_no_email_before_confirmation_and_exactly_one_after(self):
        user = self.person("w4b-confirm")
        services.apply(user)
        _, join = self.join(email=user.email)
        for _ in range(2):
            self.sync()
        join.refresh_from_db()
        self.assertEqual(join.suspension, MemberJoinEvent.Suspension.REQUESTED)
        self.assertFalse(self.suspensions().exists())
        self.assertFalse(Membership.objects.filter(slack_user_id=join.slack_user_id).exists())
        self.fake.deactivate()
        self.sync()
        self.sync()
        delivery = self.suspensions().get()
        self.assertEqual(delivery.recipient_email, user.email)
        join.refresh_from_db()
        self.assertEqual(join.slack_status, "deactivated")
        self.assertEqual(join.notice, MemberJoinEvent.Notice.SENT)
        self.assertIsNotNone(join.deactivation_confirmed_at)
        member = Membership.objects.get(slack_user_id=join.slack_user_id)
        self.assertEqual((member.user_id, member.suspension), (user.pk, "join_flow"))
        self.assertIsNotNone(member.banned_at)
        application = Application.objects.get(user=user)
        self.assertEqual((application.state, application.suspension), ("banned", "join_flow"))
        account = RosterMember.objects.get(membership=member)
        self.assertEqual((account.slack_state, account.state_source), ("deactivated", "moderator"))
        self.assertEqual(account.moderator_ref, join.moderator_id)
        self.assertEqual(JoinFlowAppeal.objects.get(join=join).state, "open")

    def test_the_email_is_recorded_only_after_the_result(self):
        user = self.person("w4b-order")
        _, join = self.join(email=user.email)
        self.fake.deactivate()
        seen = []
        real = enforcement._mail

        def check(purpose, *args, **kwargs):
            # The confirmed result and the website suspension already exist.
            row = MemberJoinEvent.objects.get(pk=join.pk)
            member = Membership.objects.get(slack_user_id=join.slack_user_id)
            seen.append((purpose, row.suspension, row.slack_status, member.suspension))
            return real(purpose, *args, **kwargs)

        with mock.patch("slack_access.enforcement._mail", side_effect=check):
            self.sync()
        self.assertEqual(seen, [("slack-join-suspended", "suspended", "deactivated", "join_flow")])
        join.refresh_from_db()
        self.assertGreaterEqual(self.suspensions().get().created_at, join.deactivation_confirmed_at)

    def test_no_dtc_identity_gets_no_email_and_records_why(self):
        body, join = self.join(email="dev+unknown-w4b@dtcdev.click")
        self.assertEqual(body["reason"], "no_dtc_identity")
        self.fake.deactivate()
        self.sync()
        join.refresh_from_db()
        self.assertEqual(join.suspension, MemberJoinEvent.Suspension.SUSPENDED)
        self.assertEqual(join.notice, MemberJoinEvent.Notice.NO_IDENTITY)
        self.assertFalse(self.suspensions().exists())
        self.assertFalse(JoinFlowAppeal.objects.exists())
        self.assertEqual(
            Membership.objects.get(slack_user_id=join.slack_user_id).suspension, "join_flow"
        )

    def test_no_pii_in_logs_or_moderator_evidence(self):
        user = self.person("w4b-pii")
        with self.assertLogs("slack_access", level=logging.INFO) as logs:
            self.join(email=user.email)
            self.fake.deactivate()
            self.sync()
        text = "\n".join(f"{record.getMessage()} {record.__dict__}" for record in logs.records)
        for secret in (user.email, MOD_TOKEN, "@"):
            self.assertNotIn(secret, text)
        bodies = json.dumps([body for _, _, body, _ in self.fake.calls])
        self.assertNotIn("@", bodies)
        self.assertNotIn(user.email, bodies)
        enqueue = next(body for method, _, body, _ in self.fake.calls if method == "POST")
        self.assertEqual(
            set(enqueue), {"workspace_id", "slack_user_id", "reason", "website_ref", "evidence"}
        )
        self.assertTrue(all(not isinstance(v, dict | list) for v in enqueue["evidence"].values()))


class AppealTests(EnforcementBase):
    def voucher(self, name="w4b-voucher"):
        user = self.person(name)
        Membership.objects.create(user=user, slack_user_id=f"UVOUCH{self.counter:04d}X")
        self.counter += 1
        return user

    def decide(self, appeal, action, *, client=None):
        with self.captureOnCommitCallbacks(execute=True):
            return (client or authenticated_studio_client(self.staff)).post(
                reverse("studio:slack-appeal-decide"),
                {
                    "idempotency_key": f"w4b-{appeal.pk}-{action}",
                    "appeal_id": appeal.pk,
                    "action": action,
                    "expected_state": "open",
                },
            )

    def test_appeal_page_requires_sign_in_and_shows_the_routes(self):
        user, join = self.suspended()
        url = reverse("slack-access:appeal")
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(user)
        page = self.client.get(url)
        self.assertContains(page, "before your request was approved")
        self.assertContains(page, "Option 1: ask a member to vouch for you")
        self.assertContains(page, "every appeal needs one of these")
        self.assertIn("no-store", page["Cache-Control"])
        # Another account sees nothing of this appeal.
        self.client.force_login(self.person("w4b-stranger"))
        self.assertContains(self.client.get(url), "There is no Slack suspension to appeal")
        # The request page links the appeal.
        self.client.force_login(user)
        self.assertContains(
            self.client.get(reverse("slack-access:application")), "Appeal the suspension"
        )

    def test_appeal_via_vouch_reinstates_once_and_records_the_edge(self):
        user, join = self.suspended()
        application = Application.objects.get(user=user)
        voucher = self.voucher()
        self.client.force_login(voucher)
        response = self.client.post(
            reverse("slack-access:vouch", args=[application.vouch_key]), {"acknowledge": "on"}
        )
        self.assertContains(response, "Your vouch is recorded")
        appeal = JoinFlowAppeal.objects.get(join=join)
        studio = authenticated_studio_client(self.staff)
        listing = studio.get(reverse("studio:slack-appeals"))
        self.assertContains(listing, join.slack_user_id)
        self.assertContains(listing, "Approve and reactivate")
        self.assertEqual(self.decide(appeal, "approve", client=studio).status_code, 302)
        appeal.refresh_from_db()
        self.assertEqual((appeal.state, appeal.route), ("approved", "vouch"))
        self.assertIsNotNone(appeal.reinstatement_requested_at)
        self.assertEqual(self.fake.count("POST", "/reinstate"), 1)
        reinstate = next(body for m, p, body, _ in self.fake.calls if p.endswith("/reinstate"))
        self.assertEqual(reinstate, {"appeal_ref": f"dtc-appeal-{appeal.pk}"})
        member = Membership.objects.get(slack_user_id=join.slack_user_id)
        self.assertIsNone(member.banned_at)
        self.assertEqual(member.suspension, "")
        voucher_member = Membership.objects.get(user=voucher)
        self.assertTrue(
            InvitationEdge.objects.filter(voucher=voucher_member, invitee=member).exists()
        )
        application.refresh_from_db()
        self.assertEqual((application.state, application.approval_source), ("joined", "appeal"))
        # No approval email until Slack confirms the reactivation.
        self.sync()
        self.assertFalse(
            EmailDelivery.objects.filter(template_key=enforcement.PURPOSE_APPEAL_APPROVED).exists()
        )
        self.fake.reactivate()
        self.sync()
        self.sync()
        join.refresh_from_db()
        self.assertEqual(join.suspension, MemberJoinEvent.Suspension.REINSTATED)
        self.assertIsNotNone(join.reactivation_confirmed_at)
        self.assertEqual(RosterMember.objects.get(membership=member).slack_state, "active")
        self.assertEqual(
            EmailDelivery.objects.filter(template_key=enforcement.PURPOSE_APPEAL_APPROVED).count(),
            1,
        )
        self.assertEqual(self.fake.count("POST", "/reinstate"), 1)
        self.assertEqual(self.suspensions().count(), 1)
        self.client.force_login(user)
        self.assertContains(
            self.client.get(reverse("slack-access:appeal")), "Your Slack account is active again"
        )
        # A replayed decision changes nothing.
        self.assertEqual(self.decide(appeal, "approve").status_code, 302)
        self.assertEqual(self.fake.count("POST", "/reinstate"), 1)

    def test_suspended_vouchers_are_blocked(self):
        user, join = self.suspended()
        application = Application.objects.get(user=user)
        other_user, _ = self.suspended("w4b-other-suspended")
        self.client.force_login(other_user)
        response = self.client.post(
            reverse("slack-access:vouch", args=[application.vouch_key]), {"acknowledge": "on"}
        )
        self.assertEqual(response.status_code, 403)
        application.refresh_from_db()
        self.assertIsNone(application.sponsor_id)

    def test_appeal_via_linkedin_without_a_prior_request(self):
        user, join = self.suspended(with_request=False)
        appeal = JoinFlowAppeal.objects.get(join=join)
        self.assertIsNone(appeal.application_id)
        self.client.force_login(user)
        url = reverse("slack-access:appeal")
        page = self.client.get(url)
        self.assertContains(page, "Start my appeal")
        # Without a request the appeal asks for the same profile step as a new
        # one (intake 2955fb98), never the old questions.
        self.assertContains(page, "Complete your profile")
        self.assertContains(page, 'name="about_me"')
        self.assertNotContains(page, "Who are you?")
        self.client.post(url, {"action": "appeal_start", "about_me": "Data"})
        appeal.refresh_from_db()
        application = appeal.application
        assert application is not None
        self.assertEqual((application.state, application.suspension), ("banned", "join_flow"))
        self.assertEqual(LearnerProfile.objects.get(user=user).about_me, "Data")
        evidence = LinkedInEvidence.objects.get(application=application)
        page = self.client.get(url)
        self.assertContains(page, f"Verification code {evidence.code}")
        self.client.post(url, {"action": "linkedin", "post_url": POST_URL, "profile_url": ""})
        evidence.refresh_from_db()
        self.assertEqual(evidence.status, "submitted")
        # The appeal never enters the ordinary pending queue.
        studio = authenticated_studio_client(self.staff)
        self.assertNotContains(studio.get(reverse("studio:slack-review")), evidence.code)
        listing = studio.get(reverse("studio:slack-appeals"))
        self.assertContains(listing, "Reviewer checklist")
        self.assertNotContains(listing, "Approve and reactivate")  # Not verified yet.
        services.review_linkedin(self.staff, application.pk, outcome="mismatch", issue="private")
        listing = studio.get(reverse("studio:slack-appeals"))
        self.assertContains(listing, 'name="expected_status" value="mismatched"', count=2)
        self.assertContains(listing, "Reviewer checklist")
        verified = studio.post(
            reverse("studio:slack-linkedin-review"),
            {
                "idempotency_key": "w4b-linkedin-verify",
                "application_id": str(application.public_id),
                "outcome": "verify",
                "expected_status": "mismatched",
                "check_post_public": "on",
                "check_author_is_claimed_profile": "on",
                "check_profile_identity_verified": "on",
                "check_post_matches_template_and_code": "on",
            },
        )
        self.assertRedirects(
            verified, reverse("studio:slack-appeals"), fetch_redirect_response=False
        )
        self.assertEqual(self.decide(appeal, "approve", client=studio).status_code, 302)
        appeal.refresh_from_db()
        self.assertEqual((appeal.state, appeal.route), ("approved", "linkedin"))
        self.assertFalse(InvitationEdge.objects.exists())  # Never for LinkedIn.
        self.assertEqual(self.fake.count("POST", "/reinstate"), 1)

    def test_decline_sends_one_email_and_never_reinstates(self):
        user, join = self.suspended()
        appeal = JoinFlowAppeal.objects.get(join=join)
        self.assertEqual(self.decide(appeal, "decline").status_code, 302)
        appeal.refresh_from_db()
        self.assertEqual(appeal.state, "declined")
        self.assertIsNotNone(appeal.outcome_notified_at)
        self.sync()
        self.assertEqual(self.fake.count("POST", "/reinstate"), 0)
        self.assertEqual(
            EmailDelivery.objects.filter(template_key=enforcement.PURPOSE_APPEAL_DECLINED).count(),
            1,
        )
        member = Membership.objects.get(slack_user_id=join.slack_user_id)
        self.assertIsNotNone(member.banned_at)
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse("slack-access:appeal")), "was declined")

    def test_approval_needs_evidence(self):
        _, join = self.suspended()
        appeal = JoinFlowAppeal.objects.get(join=join)
        response = self.decide(appeal, "approve")
        self.assertEqual(response.status_code, 409)
        appeal.refresh_from_db()
        self.assertEqual(appeal.state, "open")
        self.assertEqual(self.fake.count("POST", "/reinstate"), 0)

    def test_abuse_bans_are_not_appealable_here(self):
        user, join = self.suspended()
        appeal = JoinFlowAppeal.objects.get(join=join)
        member = Membership.objects.get(slack_user_id=join.slack_user_id)
        moderator_staff = self.person("w4b-moderator", staff=True)
        moderator_staff.user_permissions.add(_permission("ban_members"))
        services.ban(moderator_staff, member.pk)
        member.refresh_from_db()
        self.assertEqual(member.suspension, "abuse")
        self.client.force_login(user)
        url = reverse("slack-access:appeal")
        self.assertContains(self.client.get(url), "moderation policy")
        self.assertEqual(self.client.post(url, {"action": "linkedin_code"}).status_code, 403)
        self.assertEqual(self.decide(appeal, "approve").status_code, 409)
        self.assertEqual(self.fake.count("POST", "/reinstate"), 0)
        self.assertFalse(services.appealing(Application.objects.get(user=user)))

    def test_an_abuse_ban_without_a_join_flow_suspension_has_no_appeal(self):
        user = self.person("w4b-abuse-only")
        Membership.objects.create(
            user=user, slack_user_id="UABUSE0001", banned_at=timezone.now(), suspension="abuse"
        )
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse("slack-access:appeal")), "moderation policy")
        self.assertEqual(appeals.status(user).state, "moderation")

    def test_the_request_page_hides_the_invite_link_while_suspended(self):
        invite = "Invite someone you know"
        user, _ = self.suspended()
        self.client.force_login(user)
        self.assertNotContains(self.client.get(reverse("slack-access:application")), invite)
        abused = self.person("w4b-abuse-invite")
        services.apply(abused)
        Application.objects.filter(user=abused).update(state="banned", suspension="abuse")
        Membership.objects.create(
            user=abused, slack_user_id="UABUSE0002", banned_at=timezone.now(), suspension="abuse"
        )
        self.client.force_login(abused)
        self.assertNotContains(self.client.get(reverse("slack-access:application")), invite)
        member = self.voucher("w4b-active-member")
        services.apply(member)
        self.client.force_login(member)
        self.assertContains(self.client.get(reverse("slack-access:application")), invite)

    def test_studio_appeals_show_readable_reasons(self):
        self.suspended()
        page = authenticated_studio_client(self.staff).get(reverse("studio:slack-appeals"))
        self.assertContains(page, "(No approval when joining)")
        self.assertNotContains(page, "(no_effective_approval)")
        self.assertContains(page, 'class="row-list"')

    def test_permissions_for_studio_and_api(self):
        _, join = self.suspended()
        appeal = JoinFlowAppeal.objects.get(join=join)
        outsider = self.person("w4b-outsider", staff=True)
        client = authenticated_studio_client(outsider)
        self.assertIn(client.get(reverse("studio:slack-appeals")).status_code, (302, 403))
        self.assertIn(self.decide(appeal, "decline", client=client).status_code, (302, 403))
        appeal.refresh_from_db()
        self.assertEqual(appeal.state, "open")
        # The bearer API twin needs the scope and the review permission.
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic appeal reviewer",
            identity_snapshot="service:synthetic-appeal-reviewer",
        )
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic appeals",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=["slack.appeals.list", "slack.appeals.decide"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        headers: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {token.raw}"}
        self.assertEqual(self.client.get("/api/v1/admin/slack/appeals", **headers).status_code, 403)
        principal.permissions.add(_permission("review_applications"))
        listing = self.client.get("/api/v1/admin/slack/appeals", **headers)
        self.assertEqual(listing.status_code, 200, listing.content)
        row = listing.json()["appeals"][0]
        self.assertEqual((row["id"], row["state"], row["evidence_route"]), (appeal.pk, "open", ""))
        with self.captureOnCommitCallbacks(execute=True):
            decided = self.client.post(
                f"/api/v1/admin/slack/appeals/{appeal.pk}/decision",
                data=json.dumps({"action": "decline", "expected_state": "open"}),
                content_type="application/json",
                HTTP_IDEMPOTENCY_KEY="w4b-api-decline",
                **headers,
            )
        self.assertEqual(decided.status_code, 200, decided.content)
        self.assertEqual(decided.json()["state"], "declined")


class EmailGreetingTests(TestCase):
    def test_new_slack_emails_greet_nameless_accounts_without_a_stray_space(self):
        from community_base.mail.backends.ses_local import render_delivery

        context = {
            "appeal_url": "https://datatalks.club/a/",
            "request_url": "https://datatalks.club/a/",
        }
        for key in (
            enforcement.PURPOSE_SUSPENDED,
            enforcement.PURPOSE_APPEAL_APPROVED,
            enforcement.PURPOSE_APPEAL_DECLINED,
        ):
            for name, greeting in (("", "Hi,"), ("Synthetic Member", "Hi Synthetic Member,")):
                with self.subTest(key=key, name=name):
                    rendered = render_delivery(
                        EmailDelivery(template_key=key, recipient_email="dev+w4b@dtcdev.click"),
                        {"user_name": name, "site_name": "DataTalks.Club", **context},
                    )
                    self.assertIn(greeting, rendered.body_html)
                    self.assertNotIn("Hi ,", rendered.body_html)


class ScheduleTests(TestCase):
    def test_sync_is_registered_and_fired_by_the_worker(self):
        from community_base.jobs.registry import registered_schedules, validate_payload

        from core.tests import test_bootstrap_context

        names = {definition.name: definition for definition in registered_schedules()}
        self.assertEqual(names[enforcement.SYNC_SCHEDULE].cron, "*/2 * * * *")
        self.assertEqual(names[enforcement.SYNC_SCHEDULE].handler, enforcement.SYNC_HANDLER)
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {enforcement.SYNC_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # Job payloads hold opaque IDs only, so the durable registry accepts them.
        self.assertEqual(validate_payload({"join_id": 1}), {"join_id": 1})
        self.assertEqual(validate_payload({"appeal_id": 1}), {"appeal_id": 1})
