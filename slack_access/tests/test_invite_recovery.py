"""Operator invite recovery (intake f21bf1fc): preview, one send, readback, no leaks."""

import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any
from unittest.mock import Mock, patch

from allauth.account.models import EmailAddress
from community_base.kernel.services import ServiceContext
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access import enforcement, services
from slack_access.invite_join_alert import waiting_requests
from slack_access.management_services import capture_review_queue_preloaded, list_applications
from slack_access.models import (
    DTC_INVITE_LIFETIME,
    Application,
    Decision,
    InviteDestination,
    LinkedInEvidence,
    Membership,
    RosterMember,
    RosterSnapshot,
)
from slack_access.review_requests import reconcile_pending_invitations
from slack_access.slack_api import SlackReadError

WORKSPACE = "TRECOVER1"
API = "/api/v1/admin/slack/recovery/invites"
OLD_URL = "https://join.slack.com/t/synthetic-old/shared_invite/failed-canary"
NEW_URL = "https://join.slack.com/t/synthetic-new/shared_invite/working-canary"
SCOPES = ["slack.invite_recovery.preview", "slack.invite_recovery.apply"]


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE, SLACK_INVITE_URL="")
class InviteRecoveryTests(TestCase):
    def person(self, name, *, staff=False):
        user = get_user_model().objects.create_user(
            username=name, email=f"dev+{name}@dtcdev.click", is_staff=staff
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        return user

    def credential(self, *, scopes=SCOPES, permitted=True):
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name=f"Synthetic recovery {len(scopes)}{permitted}",
            identity_snapshot=f"service:synthetic-recovery-{len(scopes)}-{permitted}",
        )
        if permitted:
            principal.permissions.add(*self.perms)
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=scopes,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        return token.raw

    def setUp(self):
        self.perms = Permission.objects.filter(
            content_type__app_label="slack_access", codename="review_applications"
        )
        self.staff = self.person("recover-staff", staff=True)
        self.enterContext(override_settings(SLACK_STAFF_APPROVER_EMAIL=self.staff.email))
        self.staff.user_permissions.add(*self.perms)
        self.token = self.credential()
        services.rotate_destination(self.staff, OLD_URL)
        self.sponsor = Membership.objects.create(
            user=self.person("recover-sponsor"), slack_user_id="URECOVSPONSOR"
        )

    # --- fixtures ---------------------------------------------------------------

    def approved(self, name, *, linkedin=False):
        """An approved applicant whose first invite was emailed, as in production."""
        user = self.person(name)
        application = services.apply(user, sponsor=None if linkedin else self.sponsor)
        if linkedin:
            LinkedInEvidence.objects.filter(application=application).update(
                status=LinkedInEvidence.Status.VERIFIED
            )
        return services.review(self.staff, application.pk, approve=True)

    def token_of(self, application, key=None):
        delivery = EmailDelivery.objects.get(
            idempotency_key=key or f"slack-access:approval:{application.public_id}"
        )
        return delivery.context_data["invite_url"].rstrip("/").rsplit("/", 1)[1]

    def consumed(self, name, **kwargs):
        """Opened against the old destination, which then failed and was rotated.

        The invite then ran out without a join. This is the state the old
        redirect left behind: opened, with no invitation request, because
        ``services.redeem`` did not open one then. It is written directly; the
        tests that re-issue an invite confirm the new one through
        ``services.redeem`` as it works today.
        """
        application = self.approved(name, **kwargs)
        Decision.objects.create(application=application, actor=application.user, action="redeem")
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=timezone.now() - DTC_INVITE_LIFETIME - timedelta(hours=1),
            redirect_consumed_at=timezone.now() - timedelta(hours=1),
        )
        return application

    def spent(self, name, **kwargs):
        """Consumed after the current destination was set, and never joined."""
        application = self.consumed(name, **kwargs)
        Application.objects.filter(pk=application.pk).update(redirect_consumed_at=timezone.now())
        return application

    def rotate(self):
        services.rotate_destination(self.staff, NEW_URL)

    def requests(self, application):
        return Decision.objects.filter(application=application, action="request_invite_review")

    def api(self, method, payload=None, *, key="recover-key", token=None):
        extra: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {token or self.token}"}
        if method == "get":
            return self.client.get(API, data=payload or {}, **extra)
        return self.client.post(
            API,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
            **extra,
        )

    def preview(self, application=None):
        payload = {"application_id": str(application.public_id)} if application else {}
        response = self.api("get", payload)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def confirm(self, application, **changes):
        row = self.preview(application)["applications"][0]
        return {
            "application_id": str(application.public_id),
            "confirmed": True,
            "scope_token": row["scope_token"],
            **changes,
        }

    # --- tests --------------------------------------------------------------------

    def test_studio_recovers_one_invite_with_the_review_permission_and_confirmation(self):
        used = self.consumed("recover-studio")
        other = self.consumed("recover-other")
        Application.objects.filter(pk=used.pk).update(redirect_consumed_at=timezone.now())
        used.user.first_name = "Controlled Applicant"
        used.user.save(update_fields=["first_name"])
        self.staff.user_permissions.add(
            Permission.objects.get(content_type__app_label="core", codename="access_studio")
        )
        self.client.force_login(self.staff)
        url = reverse("studio:slack-invite-recovery")
        params = {"application_id": str(used.public_id)}
        # Consumed without a join: re-issuable to the unchanged destination (intake 62522b65).
        unchanged = self.client.get(url, params)
        self.assertContains(unchanged, "Send fresh invitation")
        self.assertNotContains(
            unchanged, "Ask a staff member who manages the upstream Slack invite"
        )
        self.assertNotContains(unchanged, "Manage the upstream Slack invite")
        InviteDestination.objects.update(ciphertext="unreadable")
        blocked = self.client.get(url, params)
        self.assertContains(blocked, "Ask a staff member who manages the upstream Slack invite")
        self.assertNotContains(blocked, "Send fresh invitation")
        self.rotate()
        response = self.client.get(url, params)
        self.assertContains(response, "Send fresh invitation")
        self.assertContains(response, f"Controlled Applicant #{used.user_id}")
        self.assertNotContains(response, NEW_URL)
        self.assertNotContains(response, used.user.email)
        form = {
            "application_id": str(used.public_id),
            "scope_token": response.context["row"]["scope_token"],
            "idempotency_key": str(response.context["idempotency_key"]),
        }
        apply_url = reverse("studio:slack-invite-recovery-apply")
        self.assertContains(
            self.client.post(apply_url, form), "Confirm the previewed scope.", status_code=400
        )
        self.assertContains(
            self.client.post(
                apply_url, {**form, "application_id": str(other.public_id), "confirmed": "true"}
            ),
            "preview it again",
            status_code=409,
        )
        for expected in ("email is queued", "already issued"):
            sent = self.client.post(apply_url, {**form, "confirmed": "true"})
            self.assertContains(sent, expected)
            self.assertContains(sent, f"Controlled Applicant #{used.user_id}")
        readback = self.client.get(url, params)
        self.assertContains(readback, "already has a current invitation")
        self.assertContains(readback, f"Controlled Applicant #{used.user_id}")
        self.assertEqual(Decision.objects.filter(action="invite_recovery").count(), 1)
        other.refresh_from_db()
        self.assertEqual(other.invite_status(), "used")
        self.client.force_login(used.user)
        self.assertEqual(self.client.get(url, params).status_code, 403)
        self.assertEqual(
            self.client.post(apply_url, {**form, "confirmed": "true"}).status_code, 403
        )

    def test_preview_is_read_only_and_reports_every_exclusion(self):
        used = self.consumed("recover-used", linkedin=True)
        expired = self.approved("recover-expired")
        Application.objects.filter(pk=expired.pk).update(
            redirect_issued_at=timezone.now() - timedelta(days=2)
        )
        self.rotate()
        self.approved("recover-active")
        unchanged = self.consumed("recover-unchanged")
        Application.objects.filter(pk=unchanged.pk).update(
            redirect_consumed_at=timezone.now() + timedelta(minutes=1)
        )
        revoked = self.consumed("recover-revoked")
        banned_sponsor = Membership.objects.create(
            user=self.person("recover-banned-sponsor"),
            slack_user_id="URECOVBANNED",
            banned_at=timezone.now(),
        )
        Application.objects.filter(pk=revoked.pk).update(sponsor=banned_sponsor)
        unproven = self.consumed("recover-unproven", linkedin=True)
        LinkedInEvidence.objects.filter(application=unproven).update(
            status=LinkedInEvidence.Status.MISMATCHED
        )
        joined = self.consumed("recover-joined")
        Membership.objects.create(user=joined.user, slack_user_id="URECOVJOINED")
        active = self.consumed("recover-slack-active")
        member = Membership.objects.create(user=active.user, slack_user_id="URECOVACTIVE")
        snapshot = RosterSnapshot.objects.create(
            workspace_id=WORKSPACE, captured_at=timezone.now(), complete=True, is_baseline=True
        )
        RosterMember.objects.create(
            workspace_id=WORKSPACE,
            slack_user_id=member.slack_user_id,
            membership=member,
            slack_state="active",
            baseline_validated=True,
            baseline_snapshot=snapshot,
            last_snapshot=snapshot,
            state_source="roster",
            state_recorded_at=timezone.now(),
        )
        unverified = self.consumed("recover-unverified")
        EmailAddress.objects.filter(user=unverified.user).update(verified=False)
        banned = self.consumed("recover-banned")
        Membership.objects.create(
            user=banned.user,
            slack_user_id="URECOVBANNEDAPP",
            present=False,
            banned_at=timezone.now(),
        )
        before = list(Application.objects.order_by("pk").values())
        decisions, mails = Decision.objects.count(), EmailDelivery.objects.count()

        data = self.preview()

        self.assertEqual(data["eligible_count"], 3)
        rows = {row["id"]: row for row in data["applications"]}
        self.assertEqual(
            set(rows), {str(used.public_id), str(expired.public_id), str(unchanged.public_id)}
        )
        self.assertEqual(rows[str(unchanged.public_id)]["invite_status"], "used")
        self.assertEqual(rows[str(unchanged.public_id)]["recovery_count"], 0)
        self.assertEqual(rows[str(used.public_id)]["invite_status"], "used")
        self.assertEqual(rows[str(used.public_id)]["approval_source"], "linkedin")
        self.assertEqual(rows[str(expired.public_id)]["invite_status"], "expired")
        self.assertEqual(rows[str(expired.public_id)]["approval_source"], "staff")
        self.assertEqual(
            data["excluded"],
            {
                "not_approved": 0,
                "banned": 1,
                "identity_ineligible": 1,
                "slack_active": 1,
                "joined": 1,
                "invite_active": 1,
                "sponsor_revoked": 1,
                "approval_unproven": 1,
                "destination_unchanged": 0,
                "reissue_limit": 0,
            },
        )
        self.assertEqual(data["destination"]["source"], "studio")
        self.assertTrue(data["destination"]["usable"])
        self.assertEqual(before, list(Application.objects.order_by("pk").values()))
        self.assertEqual(
            (decisions, mails), (Decision.objects.count(), EmailDelivery.objects.count())
        )
        body = json.dumps(data)
        for leak in ("dtcdev.click", "join.slack.com", "canary", "/redeem/"):
            self.assertNotIn(leak, body)
        self.assertTrue(AuditEvent.objects.filter(action="slack.invite_recovery.preview").exists())

    def test_apply_sends_exactly_one_fresh_invite_and_preserves_the_approval(self):
        application = self.consumed("recover-target", linkedin=True)
        old_token = self.token_of(application)
        self.rotate()
        approved_at, approved_by = application.approved_at, application.approved_by_id

        response = self.api("post", self.confirm(application))

        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result["previous_invite_status"], "used")
        self.assertEqual(result["invite_status"], "active")
        self.assertFalse(result["replayed"])
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, "linkedin")
        self.assertEqual(
            (application.approved_at, application.approved_by_id), (approved_at, approved_by)
        )
        self.assertIsNone(application.redirect_consumed_at)
        self.assertEqual(
            application.invite_expires_at - application.redirect_issued_at, timedelta(hours=24)
        )
        recovery = EmailDelivery.objects.filter(
            template_key="slack-access", idempotency_key__contains=":recovery-"
        )
        self.assertEqual(recovery.count(), 1)
        self.assertEqual(recovery.get().idempotency_key, result["delivery_key"])
        self.assertEqual(recovery.get().recipient_user_id, application.user_id)
        self.assertEqual(
            Decision.objects.filter(application=application, action="invite_recovery").count(), 1
        )
        audit = AuditEvent.objects.get(action="slack.invite_recovery.apply")
        for leak in ("dtcdev.click", "join.slack.com", "canary", "/redeem/", old_token):
            self.assertNotIn(leak, response.content.decode())
            self.assertNotIn(leak, json.dumps(audit.metadata))
        # The old token is dead; the new one is bound to the applicant and works once.
        with self.assertRaises(PermissionDenied):
            services.redeem(application.user, old_token)
        new_token = self.token_of(application, result["delivery_key"])
        with self.assertRaises(PermissionDenied):
            services.redeem(self.staff, new_token)
        # Confirming it asks for the invitation by email; it returns no Slack link.
        self.assertEqual(services.redeem(application.user, new_token), application)
        self.assertEqual(self.requests(application).count(), 1)
        self.assertEqual(self.preview(application)["open_review_request_count"], 1)
        # Still valid for another confirmation, which writes nothing; the
        # recorded join is what uses it up.
        self.assertEqual(services.redeem(application.user, new_token), application)
        self.assertEqual(self.requests(application).count(), 1)
        services.observe_join("URECOVTARGET", email=application.user.email)
        self.assertEqual(self.preview(application)["open_review_request_count"], 0)
        with self.assertRaises(PermissionDenied):
            services.redeem(application.user, new_token)

    def test_replay_conflict_and_rerun_never_send_twice(self):
        application = self.consumed("recover-once")
        self.rotate()
        payload = self.confirm(application)
        first = self.api("post", payload)
        self.assertEqual(first.status_code, 200, first.content)
        replay = self.api("post", payload)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.json()["replayed"])
        rerun = self.api("post", payload, key="recover-key-2")
        self.assertEqual(rerun.status_code, 409)
        self.assertEqual(rerun.json()["error"]["code"], "not_eligible")
        self.assertEqual(
            EmailDelivery.objects.filter(idempotency_key__contains=":recovery-").count(), 1
        )
        readback = self.preview(application)
        self.assertEqual(readback["eligible_count"], 0)
        self.assertEqual(readback["excluded"]["invite_active"], 1)

    def test_stale_preview_and_missing_destination_refuse_without_writes(self):
        application = self.consumed("recover-stale")
        self.rotate()
        payload = self.confirm(application)
        Application.objects.filter(pk=application.pk).update(
            redirect_consumed_at=timezone.now() - timedelta(minutes=5)
        )
        stale = self.api("post", payload)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "scope_conflict")

        payload = self.confirm(application)
        InviteDestination.objects.update(ciphertext="unreadable")
        missing = self.api("post", payload, key="recover-key-2")
        self.assertEqual(missing.status_code, 409)
        self.assertEqual(missing.json()["error"]["code"], "destination_unavailable")
        self.assertFalse(
            EmailDelivery.objects.filter(idempotency_key__contains=":recovery-").exists()
        )
        self.assertFalse(Decision.objects.filter(action="invite_recovery").exists())

    def test_scope_and_permission_are_both_required(self):
        application = self.consumed("recover-denied")
        self.rotate()
        payload = self.confirm(application)
        read_only = self.credential(scopes=["slack.invite_recovery.preview"])
        self.assertEqual(self.api("post", payload, token=read_only).status_code, 403)
        unpermitted = self.credential(permitted=False)
        self.assertEqual(self.api("get", token=unpermitted).status_code, 403)
        self.assertEqual(self.api("post", payload, token=unpermitted).status_code, 403)
        self.assertEqual(self.api("post", {**payload, "confirmed": False}).status_code, 400)
        self.assertEqual(self.api("post", {**payload, "extra": 1}).status_code, 400)
        self.assertFalse(
            EmailDelivery.objects.filter(idempotency_key__contains=":recovery-").exists()
        )

    # --- consumed but never joined (intake 62522b65) -------------------------------

    def test_consumed_not_joined_is_reissued_to_the_same_destination_and_can_join(self):
        """A Google sign-in on Slack's side spends the click-through without a join."""
        application = self.spent("recover-google")
        old_token = self.token_of(application)
        issued_before = Application.objects.get(pk=application.pk).redirect_issued_at
        data = self.preview()
        self.assertEqual(data["eligible_count"], 1)
        self.assertEqual(data["excluded"]["destination_unchanged"], 0)

        response = self.api("post", self.confirm(application))

        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result["previous_invite_status"], "used")
        application.refresh_from_db()
        self.assertGreater(application.redirect_issued_at, issued_before)
        self.assertIsNone(application.redirect_consumed_at)
        self.assertIsNone(application.joined_at)
        self.assertEqual(
            Decision.objects.filter(application=application, action="invite_recovery").count(), 1
        )
        audit = AuditEvent.objects.get(action="slack.invite_recovery.apply")
        for leak in ("dtcdev.click", "join.slack.com", "canary", "/redeem/", old_token):
            self.assertNotIn(leak, response.content.decode())
            self.assertNotIn(leak, json.dumps(audit.metadata))
        with self.assertRaises(PermissionDenied):
            services.redeem(application.user, old_token)
        new_token = self.token_of(application, result["delivery_key"])
        self.assertEqual(services.redeem(application.user, new_token), application)
        application.refresh_from_db()
        # Confirmed, with its request open, and still valid until the join is recorded.
        self.assertTrue(application.invite_review_requested)
        self.assertEqual(application.invite_status(), "active")
        self.assertEqual(self.preview(application)["excluded"]["invite_active"], 1)
        # A later Slack join records joined_at exactly as a first-time join does.
        services.observe_join("URECOVGOOGLE", email=application.user.email)
        application.refresh_from_db()
        self.assertIsNotNone(application.joined_at)
        self.assertEqual(application.state, Application.State.JOINED)
        readback = self.preview(application)
        self.assertEqual(readback["eligible_count"], 0)
        self.assertEqual(readback["excluded"]["not_approved"], 1)

    def test_consumed_and_joined_stays_excluded_with_or_without_rotation(self):
        joined_at = self.consumed("recover-joined-at")
        Application.objects.filter(pk=joined_at.pk).update(joined_at=timezone.now())
        member = self.consumed("recover-member")
        Membership.objects.create(user=member.user, slack_user_id="URECOVMEMBER")
        for rotated in (False, True):
            if rotated:
                self.rotate()
            data = self.preview()
            self.assertEqual(data["eligible_count"], 0)
            self.assertEqual(data["excluded"]["joined"], 2)
            for application in (joined_at, member):
                refused = self.api(
                    "post",
                    {
                        "application_id": str(application.public_id),
                        "confirmed": True,
                        "scope_token": "0" * 64,
                    },
                    key=f"recover-joined-{rotated}-{application.pk}",
                )
                self.assertEqual(refused.status_code, 409)
                self.assertEqual(refused.json()["error"]["code"], "not_eligible")
        self.assertFalse(Decision.objects.filter(action="invite_recovery").exists())

    def test_same_destination_reissue_is_capped_but_rotation_is_not(self):
        from slack_access.invite_recovery import MAX_SAME_DESTINATION_REISSUES

        application = self.spent("recover-capped")
        for attempt in range(MAX_SAME_DESTINATION_REISSUES):
            sent = self.api("post", self.confirm(application), key=f"recover-cap-{attempt}")
            self.assertEqual(sent.status_code, 200, sent.content)
            token = self.token_of(application, sent.json()["delivery_key"])
            services.redeem(application.user, token)
            Application.objects.filter(pk=application.pk).update(
                redirect_issued_at=timezone.now()
                - DTC_INVITE_LIFETIME
                - timedelta(minutes=10 * (attempt + 1)),
                redirect_consumed_at=timezone.now(),
            )
        capped = self.preview(application)
        self.assertEqual(capped["eligible_count"], 0)
        self.assertEqual(capped["excluded"]["reissue_limit"], 1)
        # A rotated destination still recovers it, exactly as before.
        self.rotate()
        row = self.preview(application)["applications"][0]
        self.assertEqual(row["recovery_count"], MAX_SAME_DESTINATION_REISSUES)
        rotated = self.api("post", self.confirm(application), key="recover-cap-rotated")
        self.assertEqual(rotated.status_code, 200, rotated.content)
        self.assertEqual(
            Decision.objects.filter(application=application, action="invite_recovery").count(),
            MAX_SAME_DESTINATION_REISSUES + 1,
        )

    # --- open manual-review requests (intake 62522b65) -----------------------------

    def test_dapier_added_mark_is_authoritative_for_the_current_review_request(self):
        application = self.consumed("dapier-direct-add")
        requested_at = datetime(2026, 12, 24, 8, 58, 52, tzinfo=UTC)
        added_at = requested_at + timedelta(hours=15)
        now = requested_at + timedelta(hours=25, minutes=42)
        Application.objects.filter(pk=application.pk).update(redirect_consumed_at=requested_at)
        request = Decision.objects.create(
            application=application, actor=application.user, action="request_invite_review"
        )
        Decision.objects.filter(pk=request.pk).update(created_at=requested_at)

        output = StringIO()
        call_command("slack_direct_addition_credential", stdout=output, stderr=StringIO())
        token = output.getvalue().strip()
        url = reverse("slack-direct-addition")

        def confirm(when, credential=token):
            return self.client.post(
                url,
                data={"email": application.user.email.upper(), "added_at": when.isoformat()},
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {credential}",
            )

        self.assertEqual(waiting_requests(now=now), 1)
        self.assertEqual(confirm(added_at, self.token).status_code, 403)
        self.assertEqual(
            confirm(requested_at - timedelta(seconds=1)).json(), {"status": "no_current_request"}
        )
        self.assertEqual(self.preview(application)["open_review_request_count"], 1)

        delivery_count = EmailDelivery.objects.count()
        for _ in range(2):
            self.assertEqual(confirm(added_at).json(), {"status": "recorded"})
        request.refresh_from_db()
        self.assertEqual(request.slack_added_at, added_at)
        self.assertEqual(request.slack_added_email, application.user.email)

        with patch("slack_access.review_requests.client_from_settings") as slack:
            reconcile_pending_invitations()
            slack.assert_not_called()
        self.assertEqual(self.preview(application)["open_review_request_count"], 0)
        self.assertEqual(self.preview(application)["invited_review_request_count"], 1)
        self.assertEqual(waiting_requests(now=now), 0)
        self.assertEqual(EmailDelivery.objects.count(), delivery_count)
        self.assertFalse(Membership.objects.filter(user=application.user).exists())

    @override_settings(SLACK_MONITOR_TOKEN="synthetic-roster-token")
    def test_direct_admin_invite_actions_overdue_review_until_slack_revokes_it(self):
        invited = self.consumed("direct-admin-add")
        waiting = self.consumed("still-waiting")
        requested_at = datetime(2026, 12, 24, 8, 58, 52, tzinfo=UTC)
        now = requested_at + timedelta(hours=25, minutes=42)
        for application in (invited, waiting):
            Application.objects.filter(pk=application.pk).update(redirect_consumed_at=requested_at)
            decision = Decision.objects.create(
                application=application, actor=application.user, action="request_invite_review"
            )
            Decision.objects.filter(pk=decision.pk).update(created_at=requested_at)

        self.assertEqual(waiting_requests(now=now), 2)
        self.assertEqual(self.preview()["open_review_request_count"], 2)

        def lookup(url, *, data, **kwargs):
            self.assertEqual(url, "https://slack.com/api/users.lookupByEmail")
            email = data["email"]
            payload = {"ok": False, "error": "users_not_found"}
            if email == invited.user.email:
                payload = {
                    "ok": True,
                    "user": {
                        "id": "UTESTINVITED",
                        "team_id": WORKSPACE,
                        "deleted": False,
                        "is_invited_user": True,
                        "profile": {"email": email.upper()},
                    },
                }
            return Mock(status_code=200, json=lambda: payload)

        with (
            patch("slack_access.slack_api.requests.post", side_effect=lookup),
            patch("slack_access.enforcement.sync"),
            patch("slack_access.enforcement.alert_overdue_bans"),
            patch("slack_access.enforcement.alert_if_invites_not_joining") as alert,
        ):
            alert.side_effect = lambda: self.assertEqual(waiting_requests(now=now), 1)
            enforcement.run_sync(Mock(), {})
            alert.assert_called_once()

        data = self.preview()
        self.assertEqual(data["open_review_request_count"], 1)
        self.assertEqual(
            [row["id"] for row in data["open_review_requests"]], [str(waiting.public_id)]
        )
        self.assertEqual(data["invited_review_request_count"], 1)
        [row] = data["invited_review_requests"]
        self.assertEqual(row["id"], str(invited.public_id))
        self.assertEqual(row["requested_at"], requested_at.isoformat())
        self.assertEqual(self.preview(invited)["open_review_request_count"], 0)
        self.assertEqual(self.preview(invited)["invited_review_request_count"], 1)
        self.assertFalse(Membership.objects.filter(user=invited.user).exists())

        with capture_review_queue_preloaded():
            queue = list_applications(
                {},
                context=ServiceContext(
                    correlation_id="test-slack-review", actor_ref=f"user:{self.staff.pk}"
                ),
            )
        self.assertEqual([row["id"] for row in queue["applications"]], [str(waiting.public_id)])

        with patch(
            "slack_access.slack_api.SlackReadClient.pending_invitation",
            side_effect=SlackReadError("ratelimited"),
        ):
            reconcile_pending_invitations()
        self.assertEqual(self.preview(invited)["invited_review_request_count"], 1)

        with patch("slack_access.slack_api.SlackReadClient.pending_invitation", return_value=False):
            reconcile_pending_invitations()
        self.assertEqual(self.preview(invited)["open_review_request_count"], 1)
        self.assertEqual(waiting_requests(now=now), 2)

    def test_preview_lists_open_manual_review_requests_until_join_or_recovery(self):
        requested = self.spent("recover-review-open")
        services.request_invite_review(requested.user)
        silent = self.spent("recover-review-silent")
        stale = self.spent("recover-review-stale")
        Decision.objects.create(
            application=stale,
            actor=stale.user,
            action="request_invite_review",
        )
        Decision.objects.filter(application=stale, action="request_invite_review").update(
            created_at=timezone.now() - timedelta(days=1)
        )
        joined = self.spent("recover-review-joined")
        services.request_invite_review(joined.user)
        Membership.objects.create(user=joined.user, slack_user_id="URECOVREVIEWJOINED")

        data = self.preview()

        self.assertEqual(data["open_review_request_count"], 1)
        [row] = data["open_review_requests"]
        self.assertEqual(row["id"], str(requested.public_id))
        self.assertEqual(row["email"], requested.user.email)
        self.assertIsNone(row["exclusion"])
        request = Decision.objects.get(application=requested, action="request_invite_review")
        self.assertEqual(row["requested_at"], request.created_at.isoformat())
        self.assertNotIn(str(silent.public_id), json.dumps(data["open_review_requests"]))
        single = self.preview(requested)
        self.assertEqual(single["open_review_request_count"], 1)
        self.assertEqual(self.preview(silent)["open_review_request_count"], 0)
        audit = AuditEvent.objects.filter(action="slack.invite_recovery.preview").last()
        self.assertNotIn(requested.user.email, json.dumps(audit.metadata))

        # The recovery re-issue answers the request; a fresh one follows the next
        # confirmation, which opens it by itself.
        sent = self.api("post", self.confirm(requested))
        self.assertEqual(sent.status_code, 200, sent.content)
        self.assertEqual(self.preview()["open_review_request_count"], 0)
        services.redeem(requested.user, self.token_of(requested, sent.json()["delivery_key"]))
        self.assertEqual(self.preview()["open_review_request_count"], 1)
        self.assertEqual(self.requests(requested).count(), 2)
        # Asking again, or confirming again, adds nothing to the open request.
        services.request_invite_review(requested.user)
        services.redeem_current(requested.user)
        self.assertEqual(self.preview()["open_review_request_count"], 1)
        self.assertEqual(self.requests(requested).count(), 2)
        [row] = self.preview()["open_review_requests"]
        self.assertEqual(row["email"], requested.user.email)
        services.observe_join("URECOVREVIEWOPEN", email=requested.user.email)
        self.assertEqual(self.preview()["open_review_request_count"], 0)
