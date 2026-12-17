"""Operator invite recovery (intake f21bf1fc): preview, one send, readback, no leaks."""

import json
from datetime import timedelta
from typing import Any

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import AuditEvent
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access import services
from slack_access.models import (
    Application,
    Decision,
    InviteDestination,
    LinkedInEvidence,
    Membership,
    RosterMember,
    RosterSnapshot,
)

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
        """Redeemed against the old destination, which then failed and was rotated."""
        application = self.approved(name, **kwargs)
        services.redeem(application.user, self.token_of(application))
        Application.objects.filter(pk=application.pk).update(
            redirect_consumed_at=timezone.now() - timedelta(hours=1)
        )
        return application

    def rotate(self):
        services.rotate_destination(self.staff, NEW_URL)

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
        blocked = self.client.get(url, params)
        self.assertContains(blocked, "Ask a staff member who manages the upstream Slack invite")
        self.assertNotContains(blocked, "Send fresh invitation")
        self.assertNotContains(blocked, "Manage the upstream Slack invite")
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

        self.assertEqual(data["eligible_count"], 2)
        rows = {row["id"]: row for row in data["applications"]}
        self.assertEqual(set(rows), {str(used.public_id), str(expired.public_id)})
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
                "destination_unchanged": 1,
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
        self.assertEqual(services.redeem(application.user, new_token), NEW_URL)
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
