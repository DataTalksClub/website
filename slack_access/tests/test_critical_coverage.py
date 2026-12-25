"""Coverage holes in the Slack approval flow: lifecycle, caps, decisions, exclusions.

Each test pins a behaviour the code has and no other test asserted: what a
refused opening leaves behind, where the operator recovery cap stops, who is
recorded as the actor of every decision, and that an excluded account stays
excluded on every entry path.
"""

import json
import unittest
from datetime import timedelta
from typing import Any
from unittest.mock import Mock, patch

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts_ext.models import IdentityState, set_identity_state
from core.models import AuditEvent
from core.operator_alerts import OperatorAlertError
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access import enforcement, join_codes, services
from slack_access.invite_join_alert import alert_if_invites_not_joining, waiting_requests
from slack_access.invite_recovery import MAX_SAME_DESTINATION_REISSUES
from slack_access.join_code_approval import join_with_code
from slack_access.models import (
    DTC_INVITE_LIFETIME,
    Application,
    Decision,
    LinkedInEvidence,
    Membership,
    RosterMember,
)
from slack_access.moderator_decisions import (
    DEFAULT_DECLINE_REASON,
    MAX_DECLINE_REASON_LENGTH,
)

from .test_invite import ENV_URL, Base
from .test_invite_join_alert import ALERT_SETTINGS, WaitingRequestsMixin

RECOVERY_API = "/api/v1/admin/slack/recovery/invites"
RECOVERY_SCOPES = ["slack.invite_recovery.preview", "slack.invite_recovery.apply"]
POST_URL = "https://www.linkedin.com/posts/synthetic-member_dtc-activity-7100000000000000001"


class CoverageBase(Base):
    def trail(self, application):
        """Every decision of the request, oldest first, as (action, actor id)."""
        return list(
            Decision.objects.filter(application=application)
            .order_by("pk")
            .values_list("action", "actor_id")
        )

    def fresh(self, application):
        return Application.objects.get(pk=application.pk)

    def expire(self, application, *, by=timedelta(seconds=1)):
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=timezone.now() - DTC_INVITE_LIFETIME - by
        )

    def vouched(self):
        application = self.apply(sponsor=False)
        return services.vouch(self.sponsor_user, application.vouch_key)


# --- 1. Invite lifecycle ---------------------------------------------------------


@override_settings(SLACK_INVITE_URL=ENV_URL)
class InviteLifecycleHoleTests(CoverageBase):
    def test_a_wrong_token_from_the_bound_account_opens_nothing_and_records_nothing(self):
        """The session alone is not the emailed link: its token must match the digest."""

        application = self.approve()
        before = self.trail(application)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, "not-the-emailed-token")
        self.client.force_login(self.applicant)
        response = self.client.post(reverse("slack-access:redeem", args=["not-the-emailed-token"]))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.has_header("Location"))
        application = self.fresh(application)
        self.assertIsNone(application.redirect_consumed_at)
        self.assertEqual(self.trail(application), before)
        self.assertFalse(application.invite_review_requested)
        # The real invite is untouched by the failed attempts.
        self.assertEqual(services.redeem(self.applicant, self.token()), application)
        self.assertTrue(self.fresh(application).invite_review_requested)

    def test_only_successful_confirmations_are_recorded_and_always_as_the_applicant(self):
        application = self.approve()
        token = self.token()
        services.redeem(self.applicant, token)
        # A repeat while the request is open writes nothing: no second ``redeem``.
        services.redeem_current(self.applicant)
        services.redeem(self.applicant, token)
        self.assertEqual(
            self.trail(application),
            [
                ("apply", self.applicant.pk),
                ("approve_staff", self.staff.pk),
                ("redeem", self.applicant.pk),
                ("request_invite_review", self.applicant.pk),
            ],
        )
        services.observe_join("UCRITJOIN01", email=self.applicant.email, joined_at=timezone.now())
        for attempt in (
            lambda: services.redeem(self.applicant, token),
            lambda: services.redeem_current(self.applicant),
            lambda: services.redeem(self.staff, token),
        ):
            with self.assertRaises(PermissionDenied):
                attempt()
        self.assertEqual(len(self.trail(application)), 4)

    def test_an_opened_invite_that_ran_out_cannot_be_reissued_by_its_owner(self):
        """``used`` is not ``expired``: only an operator recovery replaces it."""

        application = self.approve()
        services.redeem(self.applicant, self.token())
        self.expire(application)
        digest = self.fresh(application).redirect_digest
        self.assertEqual(self.fresh(application).invite_status(), "used")
        with self.assertRaisesMessage(PermissionDenied, "already used"):
            services.reissue(self.applicant)
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        self.assertEqual(self.client.post(url, {"action": "reissue"}).status_code, 403)
        application = self.fresh(application)
        self.assertEqual(application.redirect_digest, digest)
        self.assertFalse(Decision.objects.filter(action="reissue").exists())
        self.assertEqual(self.deliveries().count(), 1)
        # What the applicant has is the request the confirmation opened; asking
        # again adds nothing.
        services.request_invite_review(self.applicant)
        self.assertEqual(
            self.trail(application)[-2:],
            [("redeem", self.applicant.pk), ("request_invite_review", self.applicant.pk)],
        )

    def test_reissue_writes_a_decision_only_when_it_replaces_the_invite(self):
        application = self.approve()
        services.reissue(self.applicant)
        self.assertFalse(Decision.objects.filter(action="reissue").exists())
        self.expire(application)
        services.reissue(self.applicant)
        services.reissue(self.applicant)
        self.assertEqual(
            list(Decision.objects.filter(action="reissue").values_list("actor_id", flat=True)),
            [self.applicant.pk],
        )

    def test_an_opened_vouch_invite_that_ran_out_cannot_enter_manual_renewal(self):
        """Manual renewal is for an unused vouch invite; a confirmed one has its request."""

        application = self.vouched()
        services.redeem(self.applicant, self.token())
        self.expire(application)
        self.assertFalse(self.fresh(application).can_request_manual_renewal)
        with self.assertRaises(PermissionDenied):
            services.request_manual_renewal(self.applicant)
        with self.assertRaises(PermissionDenied):
            services.reissue(self.applicant)
        application = self.fresh(application)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertTrue(application.redirect_digest)
        self.assertFalse(Decision.objects.filter(action="request_vouch_renewal").exists())
        self.assertTrue(self.fresh(application).invite_review_requested)
        services.request_invite_review(self.applicant)
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)

    def test_a_declined_manual_renewal_ends_the_request_and_its_invite(self):
        application = self.vouched()
        token = self.token()
        self.expire(application)
        services.request_manual_renewal(self.applicant)
        services.review(self.staff, application.pk, approve=False)
        application = self.fresh(application)
        self.assertEqual(application.state, Application.State.REJECTED)
        self.assertEqual(application.redirect_digest, "")
        self.assertEqual(
            self.trail(application)[-2:],
            [("request_vouch_renewal", self.applicant.pk), ("reject", self.staff.pk)],
        )
        for attempt in (
            lambda: services.redeem(self.applicant, token),
            lambda: services.redeem_current(self.applicant),
            lambda: services.reissue(self.applicant),
            lambda: services.request_manual_renewal(self.applicant),
            lambda: services.request_invite_review(self.applicant),
        ):
            with self.assertRaises(PermissionDenied):
                attempt()
        # One invitation email for the vouch, none for the declined renewal.
        self.assertEqual(self.deliveries().count(), 1)


@override_settings(SLACK_INVITE_URL=ENV_URL, COMMUNITY_BASE=ALERT_SETTINGS)
class InviteJoinAlertHoleTests(WaitingRequestsMixin, CoverageBase):
    def setUp(self):
        super().setUp()
        self.alerts = EmailDelivery.objects.filter(purpose="ops-alert")

    def test_requests_older_than_two_weeks_are_not_todays_queue(self):
        """Replaces the 48-hour destination window: the lookback is now 14 days."""

        for name, days in (("stale-a", 30), ("stale-b", 21), ("stale-c", 15)):
            self.asked(name, ago=timedelta(days=days))
        self.assertEqual(waiting_requests(now=self.now), 0)
        self.assertFalse(alert_if_invites_not_joining(now=self.now))
        self.assertFalse(self.alerts.exists())
        # The same three inside the window are the queue.
        self.assertEqual(waiting_requests(now=self.now - timedelta(days=2)), 1)
        self.assertTrue(alert_if_invites_not_joining(now=self.now - timedelta(days=2)))

    def test_a_failing_alert_channel_never_breaks_the_enforcement_job(self):
        for name, hours in (("mute-a", 50), ("mute-b", 40), ("mute-c", 30)):
            self.asked(name, ago=timedelta(hours=hours))
        with patch(
            "slack_access.invite_join_alert.queue_ops_alert",
            side_effect=OperatorAlertError("mail_unavailable"),
        ) as queue:
            self.assertTrue(alert_if_invites_not_joining(now=self.now))
            queue.assert_called()
            # The job itself: the sync and the overdue-ban notice still finish.
            with (
                patch.object(enforcement, "sync") as sync,
                patch.object(enforcement, "alert_overdue_bans") as overdue,
                patch("slack_access.invite_join_alert.timezone.now", return_value=self.now),
            ):
                enforcement.run_sync(Mock(), {})
            sync.assert_called_once_with()
            overdue.assert_called_once_with()
            self.assertGreaterEqual(queue.call_count, 2)
        self.assertFalse(self.alerts.exists())

    def test_a_repeat_confirmation_cannot_push_the_alert_back(self):
        """Replaces the late-retry test, whose defect went with the redirect.

        The old signal measured a join against the first opening and so
        miscounted a join after a retry. Now a repeat confirmation writes
        nothing while the request is open, so it neither hides nor restarts
        the wait, and the join is what removes the request.
        """

        application = self.approve()
        token = self.token()
        services.redeem(self.applicant, token)
        confirmed_at = self.fresh(application).redirect_consumed_at
        later = confirmed_at + timedelta(hours=24, minutes=1)
        with patch("django.utils.timezone.now", return_value=confirmed_at + timedelta(hours=23)):
            services.redeem(self.applicant, token)
            services.redeem_current(self.applicant)
        self.assertEqual(len(self.trail(application)), 4)
        self.assertEqual(waiting_requests(now=later), 1)
        services.observe_join("UCRITWAIT01", email=self.applicant.email, joined_at=later)
        self.assertEqual(waiting_requests(now=later), 0)
        self.assertFalse(alert_if_invites_not_joining(now=later))


# --- 2. Recovery and reissue caps --------------------------------------------------


@override_settings(SLACK_WORKSPACE_ID="TCRITICAL1", SLACK_INVITE_URL=ENV_URL)
class RecoveryCapHoleTests(CoverageBase):
    def setUp(self):
        super().setUp()
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic critical recovery",
            identity_snapshot="service:synthetic-critical-recovery",
        )
        principal.permissions.add(*self.staff.user_permissions.all())
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=RECOVERY_SCOPES,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.principal = principal
        self.bearer = token.raw
        self.calls = 0
        self.aged = 0

    def approved(self, name):
        application = services.apply(self.person(name), sponsor=self.sponsor)
        return services.review(self.staff, application.pk, approve=True)

    def lapse(self, application, *, opened):
        """Let the invite run out, opened on the current destination or never opened.

        Each lapsed invite gets its own issue time, as in production: the
        recovery email's idempotency slot is derived from the replaced invite's.
        """
        self.aged += 1
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=timezone.now()
            - DTC_INVITE_LIFETIME
            - timedelta(minutes=10 * self.aged),
            redirect_consumed_at=timezone.now() if opened else None,
        )

    def spend(self, application):
        """Opened on the current destination, then ran out without a join."""
        self.lapse(application, opened=True)

    def api(self, method, payload):
        extra: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {self.bearer}"}
        if method == "get":
            return self.client.get(RECOVERY_API, data=payload, **extra)
        self.calls += 1
        return self.client.post(
            RECOVERY_API,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=f"critical-recovery-{self.calls}",
            **extra,
        )

    def preview(self, application):
        response = self.api("get", {"application_id": str(application.public_id)})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def recover(self, application):
        rows = self.preview(application)["applications"]
        token = rows[0]["scope_token"] if rows else "0" * 64
        return self.api(
            "post",
            {
                "application_id": str(application.public_id),
                "confirmed": True,
                "scope_token": token,
            },
        )

    def recoveries(self, application):
        return Decision.objects.filter(application=application, action="invite_recovery")

    def test_at_the_cap_the_send_itself_is_refused_and_writes_nothing(self):
        """The cap holds on ``apply``, not only in the preview's counts."""

        capped = self.approved("critical-capped")
        other = self.approved("critical-uncapped")
        for application in (capped, other):
            self.spend(application)
        for _ in range(MAX_SAME_DESTINATION_REISSUES):
            self.assertEqual(self.recover(capped).status_code, 200)
            self.spend(capped)
        digest = self.fresh(capped).redirect_digest
        mails = EmailDelivery.objects.count()

        refused = self.recover(capped)

        self.assertEqual(refused.status_code, 409, refused.content)
        self.assertEqual(refused.json()["error"]["code"], "not_eligible")
        self.assertIn("reissue_limit", refused.json()["error"]["message"])
        self.assertEqual(self.recoveries(capped).count(), MAX_SAME_DESTINATION_REISSUES)
        self.assertEqual(EmailDelivery.objects.count(), mails)
        self.assertEqual(self.fresh(capped).redirect_digest, digest)
        self.assertEqual(self.fresh(capped).invite_status(), "used")
        # The cap is counted per request: another applicant is still recoverable.
        self.assertEqual(self.recover(other).status_code, 200)
        self.assertEqual(self.recoveries(other).count(), 1)

    def test_the_cap_counts_every_earlier_recovery_including_expired_ones(self):
        """Recoveries of an unopened invite are uncapped, yet use up the opened-invite cap."""

        application = self.approved("critical-expired")
        for _ in range(MAX_SAME_DESTINATION_REISSUES + 1):
            # Never opened: expired, not used.
            self.lapse(application, opened=False)
            self.assertEqual(self.preview(application)["eligible_count"], 1)
            self.assertEqual(self.recover(application).status_code, 200)
        self.assertEqual(self.recoveries(application).count(), MAX_SAME_DESTINATION_REISSUES + 1)
        # The first opening that then runs out is already over the cap.
        self.spend(application)
        readback = self.preview(application)
        self.assertEqual(readback["eligible_count"], 0)
        self.assertEqual(readback["excluded"]["reissue_limit"], 1)
        self.assertEqual(self.recover(application).status_code, 409)

    def test_a_join_code_approval_is_not_recoverable_by_an_operator(self):
        """No sponsor and no LinkedIn evidence: the code's own page is the only way back."""

        join_codes.create_join_code(
            label="Critical stream",
            code="DTC-CRIT-26",
            created_by=self.staff,
            max_joins=5,
            starts_at=timezone.now() - timedelta(minutes=1),
            expires_at=timezone.now() + timedelta(hours=2),
        )
        application = join_with_code(self.person("critical-code"), code="DTC-CRIT-26")
        self.assertEqual(application.approval_source, Application.JOIN_CODE)
        self.spend(application)

        readback = self.preview(application)

        self.assertEqual(readback["eligible_count"], 0)
        self.assertEqual(readback["excluded"]["approval_unproven"], 1)
        refused = self.recover(application)
        self.assertEqual(refused.status_code, 409)
        self.assertIn("approval_unproven", refused.json()["error"]["message"])
        self.assertFalse(self.recoveries(application).exists())

    def test_a_sponsor_deactivated_in_slack_blocks_the_recovery(self):
        application = self.approved("critical-deactivated")
        self.spend(application)
        RosterMember.objects.create(
            workspace_id="TCRITICAL1",
            slack_user_id=self.sponsor.slack_user_id,
            membership=self.sponsor,
            slack_state=RosterMember.SlackState.DEACTIVATED,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )
        self.assertEqual(self.preview(application)["excluded"]["sponsor_revoked"], 1)
        self.assertEqual(self.recover(application).status_code, 409)
        self.assertFalse(self.recoveries(application).exists())

    def test_a_recovery_is_recorded_once_and_attributed_to_the_operator(self):
        """A service credential has no account: the audit event names the principal."""

        application = self.approved("critical-actor")
        self.spend(application)
        self.assertEqual(self.recover(application).status_code, 200)
        self.assertEqual(self.trail(application)[-1], ("invite_recovery", None))
        self.assertEqual(self.recoveries(application).count(), 1)
        audit = AuditEvent.objects.get(action="slack.invite_recovery.apply")
        self.assertEqual(audit.api_principal, self.principal)
        # The approval it restores is unchanged: still the reviewer's.
        self.assertEqual(self.fresh(application).approved_by, self.staff)


@override_settings(SLACK_INVITE_URL=ENV_URL)
class RateLimitHoleTests(CoverageBase):
    def test_the_limit_is_per_account_and_a_denied_opening_changes_nothing(self):
        application = self.approve()
        url = reverse("slack-access:application")
        self.client.force_login(self.applicant)
        with patch("slack_access.rate_limits.LIMIT", 1):
            self.assertEqual(self.client.post(url, {"action": "reissue"}).status_code, 302)
            denied = self.client.post(url, {"action": "redeem"})
            self.assertEqual(denied.status_code, 429)
            # Reading the page is never counted or refused.
            self.assertEqual(self.client.get(url).status_code, 200)
            # Another account has its own counter.
            self.client.force_login(self.sponsor_user)
            self.assertNotEqual(self.client.post(url, {"action": "redeem"}).status_code, 429)
        application = self.fresh(application)
        self.assertIsNone(application.redirect_consumed_at)
        self.assertFalse(Decision.objects.filter(action="redeem").exists())
        self.assertEqual(application.invite_status(), "active")

    def test_an_unavailable_counter_fails_closed_before_the_invite_is_opened(self):
        application = self.approve()
        self.client.force_login(self.applicant)
        with patch("slack_access.rate_limits.admit", side_effect=DatabaseError("synthetic")):
            for url, data in (
                (reverse("slack-access:application"), {"action": "redeem"}),
                (reverse("slack-access:redeem", args=[self.token()]), {}),
            ):
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response["Retry-After"], "60")
                self.assertFalse(response.has_header("Location"))
                self.assertIn("no-store", response["Cache-Control"])
        self.assertIsNone(self.fresh(application).redirect_consumed_at)
        self.assertFalse(Decision.objects.filter(action="redeem").exists())


# --- 3. Decision records -----------------------------------------------------------


@override_settings(SLACK_INVITE_URL=ENV_URL)
class DecisionRecordHoleTests(CoverageBase):
    def test_a_vouch_approval_records_the_vouch_and_the_approval_as_the_voucher(self):
        application = self.apply(sponsor=False)
        vouch_key = application.vouch_key
        services.vouch(self.sponsor_user, vouch_key)
        expected = [
            ("apply", self.applicant.pk),
            ("vouch", self.sponsor_user.pk),
            ("approve_vouch", self.sponsor_user.pk),
        ]
        self.assertEqual(self.trail(application), expected)
        # The link is spent: neither the same member nor another adds a record.
        other = self.person("critical-second-voucher")
        Membership.objects.create(user=other, slack_user_id="UCRITVOUCH2")
        for voucher in (self.sponsor_user, other):
            with self.assertRaises(services.VouchUnavailable):
                services.vouch(voucher, vouch_key)
            self.client.force_login(voucher)
            page = self.client.post(
                reverse("slack-access:vouch", args=[vouch_key]), {"acknowledge": "on"}
            )
            self.assertContains(page, "This vouching link is no longer valid.")
        self.assertEqual(self.trail(application), expected)
        self.assertEqual(self.fresh(application).approved_by, self.sponsor_user)
        self.assertEqual(self.deliveries().count(), 1)

    def test_a_linkedin_approval_records_each_step_with_its_own_actor(self):
        application = self.apply(sponsor=False)
        services.submit_linkedin(self.applicant, post_url=POST_URL)
        services.review_linkedin(self.staff, application.pk, outcome="verify", confirmed=True)
        services.review(self.staff, application.pk, approve=True)
        self.assertEqual(
            self.trail(application),
            [
                ("apply", self.applicant.pk),
                ("linkedin_submit", self.applicant.pk),
                ("linkedin_verify", self.staff.pk),
                ("approve_linkedin", self.staff.pk),
            ],
        )
        application = self.fresh(application)
        self.assertEqual(application.approval_source, "linkedin")
        self.assertIsNone(application.sponsor_id)

    def test_a_linkedin_verdict_that_is_refused_leaves_no_decision(self):
        application = self.apply(sponsor=False)
        services.submit_linkedin(self.applicant, post_url=POST_URL)
        before = self.trail(application)
        with self.assertRaises(ValueError):
            services.review_linkedin(self.staff, application.pk, outcome="verify")
        with self.assertRaises(ValueError):
            services.review_linkedin(self.staff, application.pk, outcome="mismatch", issue="bogus")
        with self.assertRaises(ValueError):
            services.review_linkedin(self.staff, application.pk, outcome="approve")
        with self.assertRaises(PermissionDenied):
            services.review_linkedin(
                self.applicant, application.pk, outcome="verify", confirmed=True
            )
        self.assertEqual(self.trail(application), before)
        evidence = LinkedInEvidence.objects.get(application=application)
        self.assertEqual(evidence.status, LinkedInEvidence.Status.SUBMITTED)
        self.assertIsNone(evidence.reviewed_by)
        # Submitted evidence alone never approves.
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=True)
        self.assertEqual(self.trail(application), before)

    def test_a_refused_approval_leaves_the_request_pending_without_a_record(self):
        application = self.apply(sponsor=False)
        before = self.trail(application)
        refusals = {
            "no vouch and no evidence": lambda: services.review(
                self.staff, application.pk, approve=True
            ),
            "not a reviewer": lambda: services.review(
                self.sponsor_user, application.pk, approve=True
            ),
            "not a reviewer declining": lambda: services.review(
                self.sponsor_user, application.pk, approve=False
            ),
        }
        for name, attempt in refusals.items():
            with self.subTest(name), self.assertRaises(PermissionDenied):
                attempt()
        application = self.fresh(application)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.approval_source, "")
        self.assertIsNone(application.approved_by)
        self.assertEqual(self.trail(application), before)
        self.assertFalse(EmailDelivery.objects.filter(recipient_user=self.applicant).exists())

    def test_an_unverified_applicant_can_be_neither_approved_nor_declined(self):
        """Both outcomes email the applicant, so both need a verified address."""

        application = self.apply()
        before = self.trail(application)
        EmailAddress.objects.filter(user=self.applicant).update(verified=False)
        for approve in (True, False):
            with self.subTest(approve=approve), self.assertRaises(PermissionDenied):
                services.review(self.staff, application.pk, approve=approve)
        self.assertEqual(self.fresh(application).state, Application.State.PENDING)
        self.assertEqual(self.trail(application), before)
        self.assertFalse(EmailDelivery.objects.filter(recipient_user=self.applicant).exists())

    def test_a_decline_reason_that_is_too_long_declines_nothing(self):
        application = self.apply()
        before = self.trail(application)
        too_long: Any
        for too_long in ("x" * (MAX_DECLINE_REASON_LENGTH + 1), None):
            with self.subTest(reason=type(too_long).__name__), self.assertRaises(ValueError):
                services.review(self.staff, application.pk, approve=False, reason=too_long)
        self.assertEqual(self.fresh(application).state, Application.State.PENDING)
        self.assertEqual(self.trail(application), before)
        self.assertFalse(EmailDelivery.objects.filter(recipient_user=self.applicant).exists())
        # The longest allowed reason declines, as the reviewer, with that reason.
        reason = "y" * MAX_DECLINE_REASON_LENGTH
        services.review(self.staff, application.pk, approve=False, reason=reason)
        self.assertEqual(self.trail(application), [*before, ("reject", self.staff.pk)])
        mail = EmailDelivery.objects.get(recipient_user=self.applicant)
        self.assertEqual(mail.context_data["details"], reason)
        self.assertNotEqual(reason, DEFAULT_DECLINE_REASON)

    def test_applying_again_never_adds_a_request_or_reopens_a_declined_one(self):
        first = self.apply()
        again = self.apply()
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(self.trail(first), [("apply", self.applicant.pk)])
        key = self.apply(self.person("critical-declined"), sponsor=False)
        declined_user = key.user
        vouch_key = key.vouch_key
        services.review(self.staff, key.pk, approve=False)
        trail = self.trail(key)
        self.assertEqual(trail[-1], ("reject", self.staff.pk))
        # Every way back in leaves the declined request declined.
        reapplied = services.apply(declined_user, sponsor=self.sponsor)
        self.assertEqual(reapplied.pk, key.pk)
        self.assertEqual(reapplied.state, Application.State.REJECTED)
        self.assertIsNone(reapplied.sponsor_id)
        with self.assertRaises(services.VouchUnavailable):
            services.vouch(self.sponsor_user, vouch_key)
        for attempt in (
            lambda: services.redeem_current(declined_user),
            lambda: services.reissue(declined_user),
            lambda: services.request_invite_review(declined_user),
            lambda: services.request_manual_renewal(declined_user),
            lambda: services.submit_linkedin(declined_user, post_url=POST_URL),
            lambda: services.review(self.staff, key.pk, approve=True),
        ):
            with self.assertRaises(PermissionDenied):
                attempt()
        self.assertEqual(self.trail(key), trail)
        self.assertEqual(Application.objects.filter(user=declined_user).count(), 1)
        self.assertFalse(
            EmailDelivery.objects.filter(recipient_user=declined_user, template_key="slack-access")
        )

    def test_a_ban_records_one_cascade_decision_per_revoked_request_as_the_moderator(self):
        application = self.apply()
        bystander = self.apply(self.person("critical-bystander"), sponsor=False)
        services.ban(self.staff, self.sponsor.pk)
        self.assertEqual(self.trail(application)[-1], ("ban_cascade", self.staff.pk))
        self.assertEqual(self.trail(bystander), [("apply", bystander.user_id)])
        application = self.fresh(application)
        self.assertEqual(application.state, Application.State.BANNED)
        self.assertEqual(application.redirect_digest, "")
        banned_at = Membership.objects.get(pk=self.sponsor.pk).banned_at
        # A repeated ban keeps the first ban time and the revoked state.
        services.ban(self.staff, self.sponsor.pk)
        self.assertEqual(Membership.objects.get(pk=self.sponsor.pk).banned_at, banned_at)
        self.assertEqual(self.fresh(application).state, Application.State.BANNED)
        # A moderator without the ban permission records nothing.
        with self.assertRaises(PermissionDenied):
            services.ban(self.sponsor_user, self.sponsor.pk)
        self.assertEqual(self.trail(bystander), [("apply", bystander.user_id)])

    # Probable bug (services.py:1287-1295): ``ban`` rewrites every application
    # of the branch and adds a ``ban_cascade`` decision on each call, although
    # the spec asks to "apply the mutation atomically and safely on repeated
    # requests" and the membership update right above it is guarded by
    # ``banned_at__isnull=True``. A repeated ban of the same incident therefore
    # duplicates the audit record of every already-revoked request.
    @unittest.expectedFailure
    def test_a_repeated_ban_adds_no_second_cascade_decision(self):
        application = self.apply()
        services.ban(self.staff, self.sponsor.pk)
        services.ban(self.staff, self.sponsor.pk)
        self.assertEqual(
            Decision.objects.filter(application=application, action="ban_cascade").count(), 1
        )


# --- 4. Eligibility exclusions -------------------------------------------------------


@override_settings(SLACK_INVITE_URL=ENV_URL)
class EligibilityExclusionHoleTests(CoverageBase):
    def test_a_quarantined_identity_is_excluded_on_every_entry_path(self):
        """An account outside the eligible identity states holds a verified address."""

        application = self.approve()
        token = self.token()
        pending = self.apply(self.person("critical-quarantine-pending"), sponsor=False)
        newcomer = self.person("critical-quarantine-new")
        decisions = Decision.objects.count()
        for account in (self.applicant, newcomer, pending.user):
            set_identity_state(account, IdentityState.States.QUARANTINED)
        refusals = {
            "apply": lambda: services.apply(newcomer),
            "redeem": lambda: services.redeem(self.applicant, token),
            "redeem_current": lambda: services.redeem_current(self.applicant),
            "reissue": lambda: services.reissue(self.applicant),
            "invite review": lambda: services.request_invite_review(self.applicant),
            "linkedin": lambda: services.submit_linkedin(pending.user, post_url=POST_URL),
            "be vouched for": lambda: services.vouch(self.sponsor_user, pending.vouch_key),
        }
        for name, attempt in refusals.items():
            with self.subTest(name), self.assertRaises(PermissionDenied):
                attempt()
        # A quarantined member cannot vouch, and a quarantined applicant cannot
        # be approved by staff either.
        set_identity_state(pending.user, IdentityState.States.ACTIVE)
        set_identity_state(self.sponsor_user, IdentityState.States.QUARANTINED)
        with self.assertRaises(PermissionDenied):
            services.vouch(self.sponsor_user, pending.vouch_key)
        set_identity_state(self.sponsor_user, IdentityState.States.ACTIVE)
        Application.objects.filter(pk=pending.pk).update(sponsor=self.sponsor)
        set_identity_state(pending.user, IdentityState.States.QUARANTINED)
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, pending.pk, approve=True)

        self.assertFalse(Application.objects.filter(user=newcomer).exists())
        self.assertEqual(self.fresh(pending).state, Application.State.PENDING)
        self.assertIsNone(self.fresh(application).redirect_consumed_at)
        self.assertEqual(Decision.objects.count(), decisions)
        self.assertEqual(self.deliveries().count(), 1)
        # The state is the only thing in the way: restored, the invite works.
        set_identity_state(self.applicant, IdentityState.States.ACTIVE)
        self.assertEqual(services.redeem(self.applicant, token), application)
        self.assertTrue(self.fresh(application).invite_review_requested)

    def test_a_banned_membership_blocks_an_approved_request_that_was_never_revoked(self):
        """The ban is read from the membership too, not only from the request's state."""

        application = self.approve()
        token = self.token()
        Membership.objects.create(
            user=self.applicant,
            slack_user_id="UCRITBANNED1",
            present=False,
            banned_at=timezone.now(),
        )
        self.assertEqual(self.fresh(application).state, Application.State.APPROVED)
        before = self.trail(application)
        self.expire(application)
        for name, attempt in {
            "reissue": lambda: services.reissue(self.applicant),
            "redeem": lambda: services.redeem(self.applicant, token),
            "redeem_current": lambda: services.redeem_current(self.applicant),
            "invite review": lambda: services.request_invite_review(self.applicant),
            "manual renewal": lambda: services.request_manual_renewal(self.applicant),
            "apply again": lambda: services.apply(self.applicant),
        }.items():
            with self.subTest(name), self.assertRaisesMessage(PermissionDenied, "revoked"):
                attempt()
        self.client.force_login(self.applicant)
        url = reverse("slack-access:application")
        for action in ("redeem", "reissue", "request_invite_review", "manual_renewal"):
            with self.subTest(action=action):
                response = self.client.post(url, {"action": action})
                self.assertEqual(response.status_code, 403)
                self.assertFalse(response.has_header("Location"))
        self.assertEqual(
            self.client.post(reverse("slack-access:redeem", args=[token])).status_code, 403
        )
        application = self.fresh(application)
        self.assertIsNone(application.redirect_consumed_at)
        self.assertEqual(application.invite_status(), "expired")
        self.assertEqual(self.trail(application), before)

    def test_a_banned_applicant_cannot_be_vouched_in_or_approved_by_staff(self):
        application = self.apply(sponsor=False)
        vouch_key = application.vouch_key
        Membership.objects.create(
            user=self.applicant,
            slack_user_id="UCRITBANNED2",
            present=False,
            banned_at=timezone.now(),
        )
        before = self.trail(application)
        with self.assertRaisesMessage(PermissionDenied, "revoked"):
            services.vouch(self.sponsor_user, vouch_key)
        # The refused vouch is rolled back whole: no sponsor, no decision.
        application = self.fresh(application)
        self.assertIsNone(application.sponsor_id)
        self.assertEqual(application.vouch_key, vouch_key)
        Application.objects.filter(pk=application.pk).update(sponsor=self.sponsor)
        with self.assertRaisesMessage(PermissionDenied, "revoked"):
            services.review(self.staff, application.pk, approve=True)
        application = self.fresh(application)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(self.trail(application), before)
        self.assertFalse(self.deliveries().exists())

    def test_an_unusable_sponsor_opens_no_request(self):
        """A banned, absent, deactivated or self sponsor is refused before any write."""

        banned = Membership.objects.create(slack_user_id="UCRITSPBAN", banned_at=timezone.now())
        absent = Membership.objects.create(slack_user_id="UCRITSPGONE", present=False)
        deactivated = Membership.objects.create(slack_user_id="UCRITSPOFF")
        RosterMember.objects.create(
            workspace_id="TCRITICAL1",
            slack_user_id=deactivated.slack_user_id,
            membership=deactivated,
            slack_state=RosterMember.SlackState.DEACTIVATED,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )
        own = Membership.objects.create(
            user=self.person("critical-self-sponsor"), slack_user_id="UCRITSPSELF", present=False
        )
        cases = {
            "banned": (self.applicant, banned),
            "absent": (self.applicant, absent),
            "deactivated": (self.applicant, deactivated),
            "self": (own.user, own),
        }
        for name, (user, sponsor) in cases.items():
            with self.subTest(name), self.assertRaisesMessage(PermissionDenied, "Invalid sponsor"):
                services.apply(user, sponsor=sponsor)
        self.assertFalse(Application.objects.exists())
        self.assertFalse(Decision.objects.exists())
        self.assertFalse(get_user_model().objects.filter(slack_approvals__isnull=False).exists())
        # The same applicant with a usable sponsor is accepted.
        self.assertEqual(self.apply().sponsor, self.sponsor)
