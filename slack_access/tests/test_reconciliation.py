"""Already-member reconciliation: eligibility, scope, idempotency, no side effects."""

import json
from datetime import timedelta
from typing import Any

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from core.models import AuditEvent
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access.models import (
    Application,
    Decision,
    InvitationEdge,
    JoinObservation,
    MemberJoinEvent,
    Membership,
    RosterMember,
    RosterSnapshot,
)

WORKSPACE = "TRECON1"
PREVIEW = "/api/v1/admin/slack/reconciliation/already-members"


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class ReconciliationTests(TestCase):
    counter = 0

    def setUp(self):
        self.staff = self.person("staff", staff=True)
        perms = Permission.objects.filter(
            content_type__app_label="slack_access", codename="review_applications"
        )
        self.staff.user_permissions.add(*perms)
        self.studio = authenticated_studio_client(self.staff)
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic reconciler",
            identity_snapshot="service:synthetic-reconciler",
        )
        principal.permissions.add(*perms)
        token = generate_token()
        self.token = token.raw
        APICredential.objects.create(
            principal=principal,
            name="Synthetic token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=["slack.reconciliation.preview", "slack.reconciliation.apply"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.snapshot = RosterSnapshot.objects.create(
            workspace_id=WORKSPACE, captured_at=timezone.now(), complete=True, is_baseline=True
        )

    def person(self, suffix, *, staff=False):
        user = get_user_model().objects.create_user(
            username=f"recon-{suffix}",
            email=f"dev+recon-{suffix}@dtcdev.click",
            is_staff=staff,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        return user

    def member(self, suffix, *, state="pending", joined_at=None, sponsor=None, **overrides):
        """A pending request plus (by default) an eligible linked baseline membership."""
        ReconciliationTests.counter += 1
        user = self.person(suffix)
        application = Application.objects.create(
            user=user,
            who="canary",
            work="canary",
            what="canary",
            state=state,
            joined_at=joined_at,
            sponsor=sponsor,
            approval_source="staff" if sponsor else "",
        )
        slack_id = f"URECON{ReconciliationTests.counter:04d}"
        membership = Membership.objects.create(user=user, slack_user_id=slack_id)
        roster = {
            "workspace_id": WORKSPACE,
            "slack_user_id": slack_id,
            "membership": membership,
            "slack_state": "active",
            "baseline_validated": True,
            "baseline_snapshot": self.snapshot,
            "last_snapshot": self.snapshot,
            "state_source": "roster",
            "state_recorded_at": timezone.now(),
        }
        RosterMember.objects.create(**roster)
        return application, membership

    def api(self, method, payload=None, key="recon-key"):
        extra: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}
        if method == "get":
            return self.client.get(PREVIEW, data=payload or {}, **extra)
        return self.client.post(
            PREVIEW,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
            **extra,
        )

    def confirm(self, preview, **changes):
        return {
            "confirmed": True,
            "expected_count": preview["eligible_count"],
            "scope_token": preview["scope_token"],
            **changes,
        }

    def preview(self):
        response = self.api("get")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_preview_is_read_only_and_reports_every_exclusion(self):
        eligible, _ = self.member("ok")
        banned, banned_member = self.member("banned")
        Membership.objects.filter(pk=banned_member.pk).update(banned_at=timezone.now())
        _, gone = self.member("gone")
        Membership.objects.filter(pk=gone.pk).update(present=False)
        _, deact = self.member("deact")
        RosterMember.objects.filter(membership=deact).update(slack_state="deactivated")
        _, nonbase = self.member("nonbase")
        RosterMember.objects.filter(membership=nonbase).update(baseline_validated=False)
        _, noroster = self.member("noroster")
        RosterMember.objects.filter(membership=noroster).delete()
        other_ws, other = self.member("otherws")
        RosterMember.objects.filter(membership=other).update(workspace_id="TOTHER")
        unverified, _ = self.member("unverified")
        EmailAddress.objects.filter(user=unverified.user).update(verified=False)
        ambiguous, amb_member = self.member("ambiguous")
        MemberJoinEvent.objects.create(
            event_id="ev-1",
            workspace_id=WORKSPACE,
            slack_user_id=amb_member.slack_user_id,
            event_time=timezone.now(),
            classification="review",
            reason="x",
            intended_action="review",
            mode="observe",
            enforcement="observed",
            identity_ambiguous=True,
        )
        Application.objects.create(
            user=self.person("stamp"), who="c", work="c", what="c", joined_at=timezone.now()
        )
        Application.objects.create(user=self.person("none"), who="c", work="c", what="c")
        before = list(Application.objects.order_by("pk").values_list("pk", "state"))
        decisions = Decision.objects.count()

        data = self.preview()

        self.assertEqual(data["eligible_count"], 1)
        self.assertEqual([row["id"] for row in data["applications"]], [str(eligible.public_id)])
        self.assertEqual(
            data["excluded"],
            {
                "timestamp_only": 1,
                "unmatched": 1,
                "not_present": 1,
                "banned": 1,
                "no_roster": 1,
                "not_baseline": 1,
                "slack_inactive": 1,
                "workspace_mismatch": 1,
                "identity_ineligible": 1,
                "identity_ambiguous": 1,
            },
        )
        self.assertEqual(
            before, list(Application.objects.order_by("pk").values_list("pk", "state"))
        )
        self.assertEqual(decisions, Decision.objects.count())
        self.assertEqual(banned.state, "pending")
        self.assertNotIn("dtcdev.click", json.dumps(data))
        self.assertTrue(AuditEvent.objects.filter(action="slack.reconciliation.preview").exists())

    def test_apply_preserves_provenance_and_has_no_side_effects(self):
        sponsor_app, sponsor = self.member("sponsor", state="joined")
        joined = timezone.now() - timedelta(days=400)
        approved_at = timezone.now() - timedelta(days=3)
        application, membership = self.member("target", joined_at=joined, sponsor=sponsor)
        Application.objects.filter(pk=application.pk).update(
            approved_at=approved_at, approved_by=self.staff, redirect_digest="digest"
        )
        plain, plain_member = self.member("plain")
        JoinObservation.objects.create(
            slack_user_id=plain_member.slack_user_id,
            classification="historical",
            joined_at=joined - timedelta(days=1),
        )
        Decision.objects.create(application=application, actor=self.staff, action="apply")
        roster_before = list(RosterMember.objects.order_by("pk").values())
        members_before = list(Membership.objects.order_by("pk").values())
        edges = InvitationEdge.objects.count()
        mail.outbox.clear()

        preview = self.preview()
        response = self.api("post", self.confirm(preview))

        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result["reconciled_count"], 2)
        self.assertEqual(result["remaining_eligible"], 0)
        self.assertFalse(result["replayed"])
        application.refresh_from_db()
        self.assertEqual(application.state, "joined")
        self.assertEqual(application.joined_at, joined)
        self.assertEqual(application.approved_at, approved_at)
        self.assertEqual(application.approved_by_id, self.staff.pk)
        self.assertEqual(application.approval_source, "staff")
        self.assertEqual(application.sponsor_id, sponsor.pk)
        self.assertEqual(application.redirect_digest, "")
        plain.refresh_from_db()
        self.assertEqual(plain.state, "joined")
        # An observed Slack join date is used; nothing is invented otherwise.
        self.assertEqual(plain.joined_at, joined - timedelta(days=1))
        self.assertIsNone(plain.approved_at)
        self.assertEqual(plain.approval_source, "")
        self.assertEqual(
            list(Decision.objects.filter(application=application).values_list("action", flat=True)),
            ["apply", "already_member"],
        )
        self.assertEqual(roster_before, list(RosterMember.objects.order_by("pk").values()))
        self.assertEqual(members_before, list(Membership.objects.order_by("pk").values()))
        self.assertEqual(edges, InvitationEdge.objects.count())
        self.assertEqual(mail.outbox, [])
        self.assertFalse(EmailDelivery.objects.exists())
        self.assertEqual(Application.objects.get(pk=sponsor_app.pk).state, "joined")
        audit = AuditEvent.objects.get(action="slack.reconciliation.apply")
        self.assertNotIn("dtcdev.click", json.dumps(audit.metadata))

    def test_idempotent_replay_and_rerun(self):
        self.member("one")
        preview = self.preview()
        body = self.confirm(preview)
        first = self.api("post", body, key="same")
        replay = self.api("post", body, key="same")
        self.assertEqual(first.status_code, 200)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(Decision.objects.filter(action="already_member").count(), 1)
        # A fresh key against the now-stale preview refuses; a fresh preview is empty.
        stale = self.api("post", body, key="other")
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["error"]["code"], "scope_conflict")
        empty = self.preview()
        self.assertEqual(empty["eligible_count"], 0)
        noop = self.api("post", self.confirm(empty), key="third")
        self.assertEqual(noop.status_code, 200)
        self.assertEqual(noop.json()["reconciled_count"], 0)
        self.assertEqual(Decision.objects.filter(action="already_member").count(), 1)

    def test_stale_scope_refuses_without_changes(self):
        application, membership = self.member("drift")
        self.member("steady")
        preview = self.preview()
        # Membership is banned between preview and confirmation.
        Membership.objects.filter(pk=membership.pk).update(banned_at=timezone.now())
        response = self.api("post", self.confirm(preview))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "scope_conflict")
        self.assertFalse(Application.objects.exclude(state="pending").exists())
        self.assertFalse(Decision.objects.filter(action="already_member").exists())
        # Same count but different content (roster state changed) also refuses.
        Membership.objects.filter(pk=membership.pk).update(banned_at=None)
        fresh = self.preview()
        RosterMember.objects.filter(membership=membership).update(
            state_recorded_at=timezone.now() + timedelta(seconds=1)
        )
        again = self.api("post", self.confirm(fresh), key="k2")
        self.assertEqual(again.status_code, 409)
        self.assertEqual(application.state, "pending")

    def test_confirmation_and_token_are_required(self):
        self.member("one")
        preview = self.preview()
        for changes, code in (
            ({"confirmed": False}, "confirmation_required"),
            ({"scope_token": "zz"}, "invalid_scope"),
            ({"expected_count": 99}, "scope_conflict"),
        ):
            response = self.api("post", self.confirm(preview, **changes), key=code)
            self.assertEqual(response.json()["error"]["code"], code)
        self.assertFalse(Application.objects.exclude(state="pending").exists())

    def test_unauthorized_actor_is_refused(self):
        self.member("one")
        self.client.logout()
        response = self.client.get(PREVIEW)
        self.assertIn(response.status_code, (401, 403))

    def test_studio_html_preview_and_confirm_share_the_service(self):
        application, _ = self.member("html")
        page = self.studio.get(reverse("studio:slack-reconciliation"))
        self.assertEqual(page.status_code, 200)
        preview = page.context["preview"]
        self.assertEqual(preview["eligible_count"], 1)
        done = self.studio.post(
            reverse("studio:slack-reconciliation-action"),
            {
                "confirmed": "true",
                "expected_count": preview["eligible_count"],
                "scope_token": preview["scope_token"],
                "idempotency_key": "html-key",
            },
        )
        self.assertEqual(done.status_code, 200, done.content)
        application.refresh_from_db()
        self.assertEqual(application.state, "joined")
        self.assertEqual(
            self.studio.get(reverse("studio:slack-reconciliation")).context["preview"][
                "eligible_count"
            ],
            0,
        )
