"""Roster baseline, invitation edges, branch scope and the Moderator branch API."""

import io
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models.deletion import ProtectedError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from core.models import AuditEvent, IdempotencyRecord
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access import graph, roster, services
from slack_access.models import (
    Application,
    InvitationEdge,
    JoinObservation,
    Membership,
    MonitorState,
    RosterMember,
    RosterSnapshot,
)
from slack_access.monitoring import BaselineRequired, poll_joins
from slack_access.slack_api import (
    ACTIVE,
    DEACTIVATED,
    RosterAccount,
    RosterExport,
    SlackMember,
    SlackReadClient,
    SlackReadError,
)

WORKSPACE = "TTEST01"


def response(body, status=200, headers=None):
    return SimpleNamespace(status_code=status, json=lambda: body, headers=headers or {})


def export(*accounts, excluded=None):
    return RosterExport(
        WORKSPACE,
        [
            RosterAccount(SlackMember(slack_id, email, inviter), state)
            for slack_id, email, state, inviter in accounts
        ],
        excluded or {"bots": 0, "invited": 0, "strangers": 0, "other_workspace": 0},
    )


def account(slack_id, email="", state=ACTIVE, inviter=""):
    return (slack_id, email, state, inviter)


class RosterClientTests(SimpleTestCase):
    @patch("slack_access.slack_api.requests.post")
    def test_roster_keeps_deactivated_humans_and_only_counts_excluded_accounts(self, post):
        post.side_effect = [
            response({"ok": True, "team_id": WORKSPACE}),
            response(
                {
                    "ok": True,
                    "members": [
                        {"id": "UACTIVE1", "profile": {"email": "dev+a@dtcdev.click"}},
                        {"id": "UDEAD001", "deleted": True, "profile": {}},
                        {"id": "UBOT0001", "is_bot": True},
                        {"id": "UBOT0002", "is_bot": True, "deleted": True},
                        {"id": "UAPP0001", "is_app_user": True},
                        {"id": "USLACKBOT"},
                        {"id": "UINVITE1", "is_invited_user": True},
                    ],
                    "response_metadata": {"next_cursor": "page-2"},
                }
            ),
            response(
                {
                    "ok": True,
                    "members": [
                        {"id": "USTRANG1", "is_stranger": True},
                        {"id": "UOTHER01", "team_id": "TOTHER1"},
                        {"id": "UGUEST01", "profile": {"guest_invited_by": "UACTIVE1"}},
                    ],
                    "response_metadata": {"next_cursor": ""},
                }
            ),
        ]
        result = SlackReadClient("synthetic-token", WORKSPACE).roster()
        states = {row.member.slack_user_id: row.state for row in result.accounts}
        self.assertEqual(states, {"UACTIVE1": ACTIVE, "UDEAD001": DEACTIVATED, "UGUEST01": ACTIVE})
        self.assertEqual(
            result.excluded, {"bots": 4, "invited": 1, "strangers": 1, "other_workspace": 1}
        )
        guest = next(row for row in result.accounts if row.member.slack_user_id == "UGUEST01")
        self.assertEqual(guest.member.inviter_slack_id, "UACTIVE1")
        self.assertNotIn("dev+a", repr(result))

    @patch("slack_access.slack_api.requests.post")
    def test_partial_roster_fetch_raises_instead_of_returning_rows(self, post):
        post.side_effect = [
            response({"ok": True, "team_id": WORKSPACE}),
            response({"ok": True, "members": [{"id": "UACTIVE1"}], "has_more": True}),
        ]
        with self.assertRaisesMessage(SlackReadError, "incomplete_pagination"):
            SlackReadClient("synthetic-token", WORKSPACE).roster()


class Fixtures:
    def person(self, suffix, *, email=None, staff=False, name=""):
        user = get_user_model().objects.create_user(
            username=f"roster-{suffix}",
            email=email or f"dev+roster-{suffix}@dtcdev.click",
            is_staff=staff,
            first_name=name,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        return user

    def member(self, slack_id, user=None, **fields):
        return Membership.objects.create(slack_user_id=slack_id, user=user, **fields)

    def edge(self, voucher, invitee, source=InvitationEdge.Source.VOUCH):
        return InvitationEdge.objects.create(voucher=voucher, invitee=invitee, source=source)


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE, SLACK_MONITOR_TOKEN="synthetic-token")
class RosterBaselineTests(Fixtures, TestCase):
    def test_complete_import_is_the_baseline_and_preserves_suspensions(self):
        matched = self.person("matched")
        snapshot, readback = roster.import_roster(
            export(
                account("UACTIVE1", matched.email.upper()),
                account("UACTIVE2"),
                account("UDEAD001", state=DEACTIVATED),
                excluded={"bots": 3, "invited": 2, "strangers": 1, "other_workspace": 0},
            )
        )
        self.assertTrue(snapshot.complete)
        self.assertTrue(snapshot.is_baseline)
        self.assertEqual(snapshot.counts["active"], 2)
        self.assertEqual(snapshot.counts["deactivated"], 1)
        self.assertEqual(snapshot.counts["excluded_bots"], 3)
        self.assertEqual(snapshot.counts["matched"], 1)
        self.assertEqual(readback["readback_ok"], 1)
        self.assertEqual(readback["readback_workspace_rows"], 3)
        dead = RosterMember.objects.get(workspace_id=WORKSPACE, slack_user_id="UDEAD001")
        self.assertEqual(dead.slack_state, DEACTIVATED)
        self.assertFalse(dead.baseline_validated)
        self.assertFalse(dead.membership.present)
        alive = RosterMember.objects.get(slack_user_id="UACTIVE1")
        self.assertTrue(alive.baseline_validated)
        self.assertEqual(alive.membership.user, matched)
        # The single monitor baseline: historical joins for active humans only.
        self.assertEqual(
            set(JoinObservation.objects.values_list("slack_user_id", flat=True)),
            {"UACTIVE1", "UACTIVE2"},
        )
        self.assertEqual(
            MonitorState.objects.get(key="slack-joins").baseline_at, snapshot.captured_at
        )
        # Baseline members have an unknown inviter: no inferred edge.
        self.assertFalse(InvitationEdge.objects.exists())
        self.assertNotIn("dtcdev", json.dumps(snapshot.counts))

    def test_rerun_is_idempotent_and_never_creates_a_second_baseline(self):
        roster_export = export(account("UACTIVE1"), account("UDEAD001", state=DEACTIVATED))
        first, _ = roster.import_roster(roster_export)
        baseline_at = MonitorState.objects.get(key="slack-joins").baseline_at
        second, readback = roster.import_roster(roster_export)
        self.assertFalse(second.is_baseline)
        self.assertEqual(second.counts["rows_created"], 0)
        self.assertEqual(second.counts["historical_observations"], 0)
        self.assertEqual(readback["readback_ok"], 1)
        self.assertEqual(RosterMember.objects.count(), 2)
        self.assertEqual(Membership.objects.count(), 2)
        self.assertEqual(JoinObservation.objects.count(), 1)
        self.assertEqual(RosterSnapshot.objects.filter(is_baseline=True).get(), first)
        self.assertEqual(MonitorState.objects.get(key="slack-joins").baseline_at, baseline_at)
        self.assertEqual(
            RosterMember.objects.get(slack_user_id="UACTIVE1").baseline_snapshot, first
        )

    def test_existing_website_bans_are_preserved_never_cleared(self):
        banned_user = self.person("banned")
        banned = self.member("UBANNED1", banned_user, banned_at=timezone.now())
        application = Application.objects.create(
            user=banned_user, who="S", work="S", what="S", state=Application.State.BANNED
        )
        snapshot, _ = roster.import_roster(export(account("UBANNED1", banned_user.email)))
        banned.refresh_from_db()
        application.refresh_from_db()
        self.assertIsNotNone(banned.banned_at)
        self.assertEqual(application.state, Application.State.BANNED)
        self.assertEqual(snapshot.counts["website_banned_members"], 1)
        self.assertEqual(snapshot.counts["website_banned_applications"], 1)
        with self.assertRaises(PermissionDenied):
            services.active_member(banned_user)

    def test_ambiguous_identity_stays_unmatched(self):
        first = self.person("ambiguous")
        self.person("ambiguous-other", email=first.email.upper())
        alias_user = self.person("alias")
        alias = "dev+roster-alias-second@dtcdev.click"
        EmailAddress.objects.create(user=alias_user, email=alias, verified=True)
        snapshot, _ = roster.import_roster(
            export(
                account("UAMBIG01", first.email),
                account("UALIAS01", alias_user.email),
                account("UALIAS02", alias),
                account("UNOBODY1", "dev+roster-unknown@dtcdev.click"),
            )
        )
        self.assertFalse(Membership.objects.exclude(user=None).exists())
        self.assertEqual(snapshot.counts["matched"], 0)
        self.assertEqual(snapshot.counts["ambiguous"], 3)
        self.assertEqual(snapshot.counts["unmatched"], 1)

    def test_dry_run_writes_nothing(self):
        counts = roster.dry_run(export(account("UACTIVE1"), account("UDEAD001", state=DEACTIVATED)))
        self.assertEqual((counts["active"], counts["deactivated"]), (1, 1))
        self.assertEqual(counts["baseline_exists"], 0)
        self.assertFalse(RosterSnapshot.objects.exists())
        self.assertFalse(Membership.objects.exists())

    def test_command_failed_fetch_is_recorded_incomplete_and_never_baseline(self):
        out = io.StringIO()
        with patch.object(
            SlackReadClient, "roster", side_effect=SlackReadError("incomplete_pagination")
        ):
            with self.assertRaisesMessage(CommandError, "incomplete_pagination"):
                call_command("slack_roster_baseline", "--import", stdout=out)
        snapshot = RosterSnapshot.objects.get()
        self.assertFalse(snapshot.complete)
        self.assertFalse(snapshot.is_baseline)
        self.assertEqual(snapshot.failure, "incomplete_pagination")
        self.assertFalse(RosterMember.objects.exists())
        self.assertIsNone(MonitorState.objects.filter(key="slack-joins").first())

    def test_command_prints_only_aggregates_and_readback(self):
        user = self.person("printed", name="Synthetic Printed Name")
        out = io.StringIO()
        with patch.object(
            SlackReadClient,
            "roster",
            return_value=export(
                account("UPRINT01", user.email), account("UDEAD001", state=DEACTIVATED)
            ),
        ):
            call_command("slack_roster_baseline", "--dry-run", stdout=out)
            self.assertFalse(RosterSnapshot.objects.exists())
            call_command("slack_roster_baseline", "--import", stdout=out)
            call_command("slack_roster_baseline", "--import", stdout=out)
        text = out.getvalue()
        self.assertIn("mode=dry-run", text)
        self.assertIn("baseline=1", text)
        self.assertIn("baseline=0", text)
        self.assertEqual(text.count("readback_ok=1"), 2)
        self.assertIn("captured_at=", text)
        for secret in ("dtcdev", "UPRINT01", "UDEAD001", "Synthetic Printed Name"):
            self.assertNotIn(secret, text)

    def test_monitor_requires_the_roster_baseline_and_reports_later_joins(self):
        with self.assertRaises(BaselineRequired):
            poll_joins(SimpleNamespace(members=lambda: []))
        roster.import_roster(export(account("UACTIVE1"), account("UDEAD001", state=DEACTIVATED)))
        counts = poll_joins(
            SimpleNamespace(
                members=lambda: [
                    SlackMember("UACTIVE1"),
                    SlackMember("UDEAD001", "dev+roster-back@dtcdev.click"),
                    SlackMember("UNEW0001", "dev+roster-new@dtcdev.click"),
                ]
            )
        )
        # A reactivated suspension and a new member are reported, never historical.
        self.assertEqual(counts["outside_flow"], 2)
        self.assertEqual(JoinObservation.objects.filter(classification="historical").count(), 1)
        out = io.StringIO()
        MonitorState.objects.all().delete()
        with self.assertRaisesMessage(CommandError, "slack_roster_baseline --import"):
            call_command("monitor_slack_joins", stdout=out)

    def test_import_adopts_an_existing_monitor_baseline_without_new_historical_rows(self):
        MonitorState.objects.create(
            key="slack-joins", baseline_at=timezone.now() - timedelta(days=3)
        )
        self.member("UOLD0001")
        snapshot, _ = roster.import_roster(export(account("UOLD0001"), account("UNEWER01")))
        self.assertTrue(snapshot.is_baseline)
        self.assertFalse(JoinObservation.objects.exists())

    def test_import_records_sponsor_and_guest_evidence_edges_but_never_infers(self):
        voucher = self.member("UVOUCH01")
        self.member("UCHILD01", sponsor=voucher)
        roster.import_roster(
            export(
                account("UVOUCH01"),
                account("UCHILD01"),
                account("UGUEST01", inviter="UVOUCH01"),
                account("UPLAIN01"),
            )
        )
        edges = {
            (edge.voucher.slack_user_id, edge.invitee.slack_user_id): edge.source
            for edge in InvitationEdge.objects.select_related("voucher", "invitee")
        }
        self.assertEqual(
            edges,
            {
                ("UVOUCH01", "UCHILD01"): "vouch",
                ("UVOUCH01", "UGUEST01"): "historical_evidence",
            },
        )


@override_settings(SLACK_INVITE_URL="https://join.slack.com/t/synthetic/shared_invite/test")
class InvitationEdgeTests(Fixtures, TestCase):
    def setUp(self):
        self.staff = self.person("staff", staff=True)
        self.staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="slack_access",
                codename__in=["review_applications", "ban_members"],
            )
        )
        self.voucher_user = self.person("voucher")
        self.voucher = self.member("UVOUCH01", self.voucher_user)
        self.answers = {"who": "Synthetic", "work": "Synthetic", "what": "Synthetic"}

    def test_confirmed_vouched_membership_creates_one_vouch_edge(self):
        applicant = self.person("applicant")
        application = services.apply(applicant, **self.answers)
        services.vouch(self.voucher_user, application.vouch_key)
        self.assertFalse(InvitationEdge.objects.exists())
        services.observe_join("UINVITE1", applicant.email, joined_at=timezone.now())
        edge = InvitationEdge.objects.get()
        self.assertEqual((edge.voucher, edge.invitee.slack_user_id), (self.voucher, "UINVITE1"))
        self.assertEqual(edge.source, "vouch")
        self.assertEqual(edge.application, application)
        services.observe_join("UINVITE1", applicant.email, joined_at=timezone.now())
        self.assertEqual(InvitationEdge.objects.count(), 1)

    def test_approval_without_voucher_gets_no_edge(self):
        applicant = self.person("linkedin")
        Application.objects.create(
            user=applicant,
            state=Application.State.APPROVED,
            approval_source="linkedin",
            approved_at=timezone.now() - timedelta(minutes=1),
            **self.answers,
        )
        services.observe_join("ULINKED1", applicant.email, joined_at=timezone.now())
        self.assertTrue(
            Membership.objects.filter(slack_user_id="ULINKED1", user=applicant).exists()
        )
        self.assertFalse(InvitationEdge.objects.exists())

    def test_edges_survive_suspension_and_cannot_be_deleted_with_members(self):
        invitee = self.member("UINVITE1")
        edge = self.edge(self.voucher, invitee)
        services.ban(self.staff, invitee.pk)
        edge.refresh_from_db()
        invitee.refresh_from_db()
        self.assertIsNotNone(invitee.banned_at)
        with self.assertRaises(ProtectedError):
            invitee.delete()

    def test_suspended_or_deactivated_members_cannot_vouch(self):
        applicant = self.person("applicant")
        application = services.apply(applicant, **self.answers)
        RosterMember.objects.create(
            workspace_id=WORKSPACE,
            slack_user_id="UVOUCH01",
            membership=self.voucher,
            slack_state=DEACTIVATED,
            state_source="moderator",
            state_recorded_at=timezone.now(),
        )
        with self.assertRaises(PermissionDenied):
            services.vouch(self.voucher_user, application.vouch_key)
        with self.assertRaises(PermissionDenied):
            services.apply(self.person("other"), sponsor=self.voucher, **self.answers)
        RosterMember.objects.update(slack_state=ACTIVE)
        legacy = services.apply(self.person("legacy"), sponsor=self.voucher, **self.answers)
        RosterMember.objects.update(slack_state=DEACTIVATED)
        with self.assertRaisesMessage(PermissionDenied, "Sponsor access has been revoked"):
            services.review(self.staff, legacy.pk, approve=True)
        RosterMember.objects.update(slack_state=ACTIVE)
        self.voucher.banned_at = timezone.now()
        self.voucher.save(update_fields=["banned_at"])
        second = services.apply(self.person("second"), **self.answers)
        with self.assertRaisesMessage(PermissionDenied, "revoked"):
            services.vouch(self.voucher_user, second.vouch_key)


class BranchScopeTests(Fixtures, TestCase):
    def setUp(self):
        # A -> B -> C -> D -> E, B -> F, A -> G (unrelated to B's branch), X baseline.
        self.a, self.b, self.c, self.d, self.e, self.f, self.g, self.x = (
            self.member(f"U{name}000001") for name in "ABCDEFGX"
        )
        self.edge(self.a, self.b)
        self.edge(self.b, self.c)
        self.edge(self.c, self.d, InvitationEdge.Source.HISTORICAL)
        self.edge(self.d, self.e)
        self.edge(self.b, self.f)
        self.edge(self.a, self.g)

    def nodes(self, incident):
        result = graph.branch(incident)
        return result, {node.membership_id: node for node in result.members}

    def test_root_is_the_direct_voucher_and_scope_reaches_any_depth(self):
        result, nodes = self.nodes(self.c)
        self.assertEqual(result.root_id, self.b.pk)
        self.assertEqual(result.root_relation, "direct_voucher")
        self.assertEqual(set(nodes), {self.b.pk, self.c.pk, self.d.pk, self.e.pk, self.f.pk})
        self.assertEqual(nodes[self.e.pk].depth, 3)
        self.assertEqual(nodes[self.e.pk].invited_by_id, self.d.pk)
        self.assertEqual(nodes[self.d.pk].edge_source, "historical_evidence")
        self.assertIsNone(nodes[self.b.pk].invited_by_id)
        # Never above the direct voucher, never the unrelated sibling branch.
        self.assertNotIn(self.a.pk, nodes)
        self.assertNotIn(self.g.pk, nodes)

    def test_incident_without_an_inbound_edge_is_its_own_root(self):
        result, nodes = self.nodes(self.a)
        self.assertEqual(result.root_relation, "incident")
        self.assertEqual(len(nodes), 7)
        self.assertNotIn(self.x.pk, nodes)

    def test_baseline_member_without_an_edge_pulls_in_nobody(self):
        result, nodes = self.nodes(self.x)
        self.assertEqual(set(nodes), {self.x.pk})
        self.assertEqual(result.root_relation, "incident")

    def test_members_are_deduplicated_even_with_a_cycle(self):
        loop_a, loop_b = self.member("ULOOP0001"), self.member("ULOOP0002")
        self.edge(loop_a, loop_b)
        self.edge(loop_b, loop_a)
        result, nodes = self.nodes(loop_a)
        self.assertEqual(len(result.members), 2)
        self.assertEqual(set(nodes), {loop_a.pk, loop_b.pk})

    def test_ban_applies_exactly_the_branch_and_pending_vouched_requests(self):
        staff = self.person("staff", staff=True)
        staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="slack_access", codename="ban_members"
            )
        )
        pending_user = self.person("pending")
        pending = Application.objects.create(
            user=pending_user, sponsor=self.f, who="S", work="S", what="S"
        )
        unrelated_user = self.person("unrelated")
        unrelated = Application.objects.create(
            user=unrelated_user, sponsor=self.g, who="S", work="S", what="S"
        )
        self.assertEqual(services.ban(staff, self.c.pk), 5)
        banned = set(Membership.objects.exclude(banned_at=None).values_list("pk", flat=True))
        self.assertEqual(banned, {self.b.pk, self.c.pk, self.d.pk, self.e.pk, self.f.pk})
        pending.refresh_from_db()
        unrelated.refresh_from_db()
        self.assertEqual(pending.state, Application.State.BANNED)
        self.assertEqual(unrelated.state, Application.State.PENDING)
        self.assertEqual(InvitationEdge.objects.count(), 6)


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class BranchAPITests(Fixtures, TestCase):
    SCOPES = ["slack.branches.preview", "slack.branches.suspend", "slack.members.slack_status"]

    def credential(self, principal, scopes):
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic Moderator token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=scopes,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        return token.raw

    def setUp(self):
        self.ban_permission = Permission.objects.get(
            content_type__app_label="slack_access", codename="ban_members"
        )
        self.principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic Moderator",
            identity_snapshot="service:synthetic-moderator",
        )
        self.principal.permissions.add(self.ban_permission)
        self.token = self.credential(self.principal, self.SCOPES)
        voucher_user = self.person("voucher", name="Synthetic Voucher")
        self.voucher = self.member("UVOUCH01", voucher_user)
        self.spammer = self.member("USPAM001", self.person("spammer"))
        self.child = self.member("UCHILD01")
        self.unrelated = self.member("UOTHER01")
        self.edge(self.voucher, self.spammer)
        self.edge(self.spammer, self.child)

    def get(self, slack_id, token=None):
        return self.client.get(
            f"/api/v1/admin/slack/branches/{slack_id}/",
            HTTP_AUTHORIZATION=f"Bearer {token or self.token}",
        )

    def post(self, path, payload, key="synthetic-key", token=None):
        return self.client.post(
            path,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
            HTTP_AUTHORIZATION=f"Bearer {token or self.token}",
        )

    def suspend(self, payload, key="synthetic-suspend", slack_id="USPAM001"):
        return self.post(f"/api/v1/admin/slack/branches/{slack_id}/suspend", payload, key)

    def status(self, payload, key="synthetic-status", slack_id="USPAM001"):
        return self.post(f"/api/v1/admin/slack/members/{slack_id}/slack-status", payload, key)

    def confirmation(self, preview, **changes):
        return {
            "confirmed": True,
            "expected_count": preview["affected_count"],
            "scope_token": preview["scope_token"],
            "moderator_ref": "mod-item-42",
            **changes,
        }

    def test_preview_contract_is_exact_and_private(self):
        response = self.get("USPAM001")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        body = response.json()
        self.assertEqual(
            set(body),
            {
                "workspace_id",
                "incident_slack_user_id",
                "root_slack_user_id",
                "root_relation",
                "affected_count",
                "scope_token",
                "members",
                "lineage",
            },
        )
        self.assertEqual(body["workspace_id"], WORKSPACE)
        self.assertEqual(body["root_slack_user_id"], "UVOUCH01")
        self.assertEqual(body["root_relation"], "direct_voucher")
        self.assertEqual(body["affected_count"], 3)
        self.assertRegex(body["scope_token"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            body["members"],
            [
                {
                    "slack_user_id": "UVOUCH01",
                    "depth": 0,
                    "invited_by": None,
                    "edge_source": None,
                    "dtc_display_name": "Synthetic Voucher",
                    "slack_state": "active",
                    "website_banned": False,
                },
                {
                    "slack_user_id": "USPAM001",
                    "depth": 1,
                    "invited_by": "UVOUCH01",
                    "edge_source": "vouch",
                    "dtc_display_name": None,
                    "slack_state": "active",
                    "website_banned": False,
                },
                {
                    "slack_user_id": "UCHILD01",
                    "depth": 2,
                    "invited_by": "USPAM001",
                    "edge_source": "vouch",
                    "dtc_display_name": None,
                    "slack_state": "active",
                    "website_banned": False,
                },
            ],
        )
        self.assertNotIn("dtcdev", response.content.decode())

    def application(self, member, **fields):
        fields.setdefault("state", Application.State.JOINED)
        fields.setdefault("joined_at", timezone.now())
        fields.setdefault("approved_at", timezone.now())
        return Application.objects.create(user=member.user, who="S", work="S", what="S", **fields)

    def lineage(self, slack_id="USPAM001"):
        response = self.get(slack_id)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["lineage"]

    def test_lineage_names_the_direct_inviter_and_voucher_approver_once_each(self):
        self.application(
            self.spammer,
            sponsor=self.voucher,
            approval_source=Application.VOUCH_APPROVAL,
            approved_by=self.voucher.user,
        )
        lineage = self.lineage()
        self.assertEqual(lineage["inviter"], {"slack_user_id": "UVOUCH01", "edge_source": "vouch"})
        self.assertEqual(
            lineage["approver"],
            {"slack_user_id": "UVOUCH01", "classification": "member", "approval_source": "vouch"},
        )
        self.assertNotIn("UCHILD01", json.dumps(lineage))

    def test_site_reviewer_with_own_membership_is_a_valid_approver_not_an_exemption(self):
        reviewer = self.person("reviewer", staff=True)
        reviewer.user_permissions.add(
            Permission.objects.get(content_type__app_label="slack_access", codename="ban_members")
        )
        self.member("UREVIEW1", reviewer)
        self.application(
            self.spammer, sponsor=self.voucher, approval_source="staff", approved_by=reviewer
        )
        self.assertEqual(
            self.lineage()["approver"],
            {"slack_user_id": "UREVIEW1", "classification": "member", "approval_source": "staff"},
        )
        # Never reads further up than the direct voucher.
        self.edge(self.member("UGRANDP1"), self.voucher)
        self.assertNotIn("UGRANDP1", json.dumps(self.lineage()))

    def test_inviter_needs_no_linked_website_account_and_historical_edges_count(self):
        self.edge(self.member("UHIST001"), self.unrelated, InvitationEdge.Source.HISTORICAL)
        self.assertEqual(
            self.lineage("UOTHER01")["inviter"],
            {"slack_user_id": "UHIST001", "edge_source": "historical_evidence"},
        )

    def test_approver_without_own_membership_or_actor_is_never_named(self):
        application = self.application(
            self.spammer, approval_source="linkedin", approved_by=self.person("outsider")
        )
        self.assertEqual(
            self.lineage()["approver"],
            {"slack_user_id": None, "classification": "unlinked", "approval_source": "linkedin"},
        )
        application.approved_by = None
        application.save()
        self.assertEqual(
            self.lineage()["approver"],
            {"slack_user_id": None, "classification": "system", "approval_source": "linkedin"},
        )

    def test_application_that_did_not_admit_the_member_is_unverified(self):
        application = self.application(
            self.spammer,
            state=Application.State.PENDING,
            joined_at=None,
            approval_source="vouch",
            approved_by=self.voucher.user,
        )
        self.assertEqual(self.lineage()["approver"]["classification"], "unverified")
        self.assertIsNone(self.lineage()["approver"]["slack_user_id"])
        # Approved, but with no join evidence for this Slack ID: still unverified.
        application.state = Application.State.APPROVED
        application.save()
        self.assertEqual(self.lineage()["approver"]["classification"], "unverified")
        # A website-approved join observation pointing at this application is evidence.
        JoinObservation.objects.create(
            slack_user_id="USPAM001", application=application, classification="website_approved"
        )
        self.assertEqual(self.lineage()["approver"]["slack_user_id"], "UVOUCH01")

    def test_lineage_is_empty_without_edge_or_approval(self):
        self.assertEqual(self.lineage("UOTHER01"), {"inviter": None, "approver": None})
        self.application(
            self.spammer,
            state=Application.State.PENDING,
            joined_at=None,
            approved_at=None,
            sponsor=self.voucher,
        )
        self.assertIsNone(self.lineage()["approver"])

    def assert_moderator_contract(self, body):
        """The rules Moderator M2 enforces before acting on a branch."""
        members = body["members"]
        by_id = {member["slack_user_id"]: member for member in members}
        self.assertEqual(body["workspace_id"], WORKSPACE)
        self.assertEqual(len(by_id), len(members))
        self.assertEqual(body["affected_count"], len(by_id))
        self.assertEqual(by_id[body["root_slack_user_id"]]["depth"], 0)
        self.assertIsNone(by_id[body["root_slack_user_id"]]["invited_by"])
        self.assertIn(body["incident_slack_user_id"], by_id)
        for member in members:
            if member["slack_user_id"] == body["root_slack_user_id"]:
                continue
            self.assertIn(member["invited_by"], by_id)
            self.assertEqual(member["depth"], by_id[member["invited_by"]]["depth"] + 1)

    def test_every_branch_satisfies_the_moderator_contract(self):
        # Deeper chain, a sibling, a cycle, and an edge-less baseline member.
        grandchild = self.member("UGRAND01")
        self.edge(self.child, grandchild, InvitationEdge.Source.HISTORICAL)
        self.edge(grandchild, self.member("UGREAT01"))
        self.edge(self.voucher, self.member("USIBLING1"))
        loop_a, loop_b = self.member("ULOOP0001"), self.member("ULOOP0002")
        self.edge(loop_a, loop_b)
        self.edge(loop_b, loop_a)
        for slack_id in ("USPAM001", "UVOUCH01", "UCHILD01", "UGREAT01", "ULOOP0001", "UOTHER01"):
            with self.subTest(incident=slack_id):
                response = self.get(slack_id)
                self.assertEqual(response.status_code, 200, response.content)
                self.assert_moderator_contract(response.json())
        great = self.get("UGREAT01").json()
        self.assertEqual(great["root_slack_user_id"], "UGRAND01")
        self.assertEqual(great["affected_count"], 2)
        deep = self.get("UCHILD01").json()
        self.assertEqual(
            {m["slack_user_id"]: m["depth"] for m in deep["members"]},
            {"USPAM001": 0, "UCHILD01": 1, "UGRAND01": 2, "UGREAT01": 3},
        )
        preview = self.get("USPAM001").json()
        suspended = self.suspend(self.confirmation(preview)).json()
        self.assert_moderator_contract(suspended)

    def test_auth_permission_and_lookup_errors(self):
        self.assertEqual(self.client.get("/api/v1/admin/slack/branches/USPAM001/").status_code, 401)
        self.assertEqual(self.get("UNKNOWN01").status_code, 404)
        self.assertEqual(self.get("not-a-slack-id").status_code, 400)
        self.assertEqual(
            self.status({"slack_state": "deactivated"}, slack_id="UNKNOWN01").status_code, 404
        )
        unscoped = self.credential(self.principal, ["slack.branches.preview"])
        self.assertEqual(
            self.post(
                "/api/v1/admin/slack/branches/USPAM001/suspend", {"confirmed": True}, token=unscoped
            ).status_code,
            403,
        )
        reviewer = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic reviewer only",
            identity_snapshot="service:synthetic-reviewer-only",
        )
        reviewer.permissions.add(
            Permission.objects.get(
                content_type__app_label="slack_access", codename="review_applications"
            )
        )
        self.assertEqual(
            self.get("USPAM001", token=self.credential(reviewer, self.SCOPES)).status_code, 403
        )

    def test_suspend_requires_confirmation_and_applies_exactly_the_preview(self):
        preview = self.get("USPAM001").json()
        self.assertEqual(self.suspend(self.confirmation(preview, confirmed=False)).status_code, 400)
        self.assertEqual(
            self.suspend(
                self.confirmation(preview, scope_token="0" * 64), key="wrong-token"
            ).status_code,
            409,
        )
        self.assertEqual(
            self.suspend(
                self.confirmation(preview, expected_count=2), key="wrong-count"
            ).status_code,
            409,
        )
        self.assertEqual(
            self.suspend(
                self.confirmation(preview, moderator_ref="bad ref!"), key="bad-ref"
            ).status_code,
            400,
        )
        response = self.suspend(self.confirmation(preview))
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertFalse(body["replayed"])
        self.assertEqual(body["affected_count"], 3)
        self.assertEqual(
            [m["slack_user_id"] for m in body["members"]], ["UVOUCH01", "USPAM001", "UCHILD01"]
        )
        self.assertTrue(all(member["website_banned"] for member in body["members"]))
        self.assertEqual(
            set(Membership.objects.exclude(banned_at=None).values_list("slack_user_id", flat=True)),
            {"UVOUCH01", "USPAM001", "UCHILD01"},
        )
        evidence = json.dumps(list(AuditEvent.objects.values("metadata")), default=str)
        evidence += json.dumps(list(IdempotencyRecord.objects.values("result")), default=str)
        self.assertNotIn("Synthetic Voucher", evidence)
        self.assertNotIn("dtcdev", evidence)

    def test_suspend_replay_returns_the_same_members_and_rejects_a_changed_body(self):
        preview = self.get("USPAM001").json()
        body = self.suspend(self.confirmation(preview)).json()
        replay = self.suspend(self.confirmation(preview))
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["members"], body["members"])
        conflict = self.suspend(self.confirmation(preview, moderator_ref="other"))
        self.assertEqual(conflict.json()["error"]["code"], "idempotency_conflict")
        self.assertEqual(Membership.objects.exclude(banned_at=None).count(), 3)

    def test_changed_branch_after_preview_is_a_scope_conflict(self):
        preview = self.get("USPAM001").json()
        self.edge(self.child, self.member("ULATE001"))
        response = self.suspend(self.confirmation(preview, expected_count=3))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"]["code"], "scope_conflict")
        self.assertFalse(Membership.objects.exclude(banned_at=None).exists())

    def test_slack_status_is_recorded_per_account_and_idempotent(self):
        first = self.status({"slack_state": "deactivated", "moderator_ref": "mod-item-42"})
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(
            {k: v for k, v in first.json().items() if k != "recorded_at"},
            {
                "workspace_id": WORKSPACE,
                "slack_user_id": "USPAM001",
                "slack_state": "deactivated",
                "changed": True,
                "replayed": False,
            },
        )
        self.assertTrue(
            self.status({"slack_state": "deactivated", "moderator_ref": "mod-item-42"}).json()[
                "replayed"
            ]
        )
        again = self.status({"slack_state": "deactivated"}, key="second-report")
        self.assertFalse(again.json()["changed"])
        self.assertEqual(RosterMember.objects.get().moderator_ref, "mod-item-42")
        self.assertEqual(self.status({"slack_state": "gone"}, key="bad-state").status_code, 400)
        self.assertEqual(self.get("USPAM001").json()["members"][1]["slack_state"], "deactivated")
        # A recorded Slack outcome is not a website ban, and a ban is never cleared by one.
        self.assertIsNone(Membership.objects.get(slack_user_id="USPAM001").banned_at)
        reactivated = self.status({"slack_state": "active"}, key="reactivated")
        self.assertTrue(reactivated.json()["changed"])

    def test_studio_preview_suspend_and_status_share_the_service(self):
        staff = self.person("studio-staff", staff=True)
        staff.user_permissions.add(self.ban_permission)
        studio = authenticated_studio_client(staff)
        page = studio.get(reverse("studio:slack-moderation"), {"slack_user_id": "UCHILD01"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "the incident's direct voucher")
        self.assertContains(page, "UCHILD01")
        preview = page.context["preview"]
        self.assertEqual(preview["root_slack_user_id"], "USPAM001")
        self.assertEqual(preview["affected_count"], 2)
        done = studio.post(
            reverse("studio:slack-moderation-action"),
            {
                "slack_user_id": "UCHILD01",
                "confirmed": "true",
                "expected_count": 2,
                "scope_token": preview["scope_token"],
                "idempotency_key": "studio-suspend",
            },
        )
        self.assertEqual(done.status_code, 200, done.content)
        self.assertEqual(
            set(Membership.objects.exclude(banned_at=None).values_list("slack_user_id", flat=True)),
            {"USPAM001", "UCHILD01"},
        )
        recorded = studio.post(
            reverse("studio:slack-member-status"),
            {
                "slack_user_id": "USPAM001",
                "slack_state": "deactivated",
                "idempotency_key": "studio-status",
            },
        )
        self.assertEqual(recorded.status_code, 200, recorded.content)
        self.assertEqual(RosterMember.objects.get().slack_state, "deactivated")
        reviewer = self.person("studio-reviewer", staff=True)
        reviewer.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="slack_access", codename="review_applications"
            )
        )
        self.assertEqual(
            authenticated_studio_client(reviewer)
            .get(reverse("studio:slack-moderation"))
            .status_code,
            403,
        )


class LineageCredentialCommandTests(Fixtures, TestCase):
    def issue(self, directory, *extra):
        path = f"{directory}/token"
        out, err = io.StringIO(), io.StringIO()
        call_command(
            "slack_moderation_lineage_credential",
            "--token-file",
            path,
            *extra,
            stdout=out,
            stderr=err,
        )
        return path, out.getvalue(), err.getvalue()

    def test_issues_a_read_only_preview_credential_into_a_private_file_and_rotates(self):
        import os
        import stat
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            path, out, err = self.issue(directory)
            token = open(path).read()
            self.assertTrue(token.startswith("dtca_v1_"))
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(out, "")
            self.assertNotIn(token, err)
            principal = APIPrincipal.objects.get(
                identity_snapshot="service:slack-moderation-lineage"
            )
            self.assertEqual(principal.kind, APIPrincipal.Kind.SERVICE)
            credential = principal.credentials.get()
            self.assertEqual(credential.scopes, ["slack.branches.preview"])
            self.assertLess(credential.expires_at, timezone.now() + timedelta(days=90))
            for event in AuditEvent.objects.all():
                self.assertNotIn(token, json.dumps([event.metadata, event.changes]))
            voucher = self.member("UVOUCH01", self.person("voucher"))
            spammer = self.member("USPAM001", self.person("spammer"))
            self.edge(voucher, spammer)
            auth = f"Bearer {token}"
            read = self.client.get(
                "/api/v1/admin/slack/branches/USPAM001/", HTTP_AUTHORIZATION=auth
            )
            self.assertEqual(read.status_code, 200, read.content)
            self.assertEqual(
                read.json()["lineage"]["inviter"],
                {"slack_user_id": "UVOUCH01", "edge_source": "vouch"},
            )
            # No write scope: neither the branch suspension nor a Slack status can be recorded.
            for path_, body in (
                ("/api/v1/admin/slack/branches/USPAM001/suspend", {}),
                (
                    "/api/v1/admin/slack/members/USPAM001/slack-status",
                    {"slack_state": "deactivated"},
                ),
            ):
                denied = self.client.post(
                    path_,
                    data=json.dumps(body),
                    content_type="application/json",
                    HTTP_IDEMPOTENCY_KEY="synthetic",
                    HTTP_AUTHORIZATION=auth,
                )
                self.assertIn(denied.status_code, (401, 403), denied.content)
            self.assertFalse(Membership.objects.filter(banned_at__isnull=False).exists())
            # An existing file is never overwritten; rotation revokes the old credential only.
            with self.assertRaises(CommandError):
                self.issue(directory)
            os.unlink(path)
            self.issue(directory, "--revoke-previous")
            credential.refresh_from_db()
            self.assertIsNotNone(credential.revoked_at)
            self.assertEqual(principal.credentials.filter(revoked_at=None).count(), 1)
            self.assertEqual(APIPrincipal.objects.filter(kind="service").count(), 1)
