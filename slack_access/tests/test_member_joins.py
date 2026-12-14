"""Dapier Slack join callback: authentication, schema, idempotency, policy and report."""

import io
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest import mock

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from core.models import AuditEvent
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import normalize_scopes
from management_auth.tokens import encode_secret, generate_token
from slack_access import joins
from slack_access.models import (
    Application,
    InvitationEdge,
    JoinObservation,
    MemberJoinEvent,
    Membership,
    RosterMember,
    RosterSnapshot,
)

WORKSPACE = "TSYNTH01"
URL = "/api/slack/member-joined"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
#: A configured Moderator client (W4b); the network is never reached in these tests.
MOD_URL = "https://mod.example.test"
MOD_TOKEN = "synthetic-moderator-token"


def _epoch(moment):
    return int(moment.timestamp())


def _permission(codename):
    return Permission.objects.get(content_type__app_label="slack_access", codename=codename)


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class MemberJoinCallbackTests(TestCase):
    def setUp(self):
        self.token = self.credential()
        self.counter = 0

    # --- helpers -------------------------------------------------------------

    def credential(
        self,
        *,
        kind=APIPrincipal.Kind.SERVICE,
        permission=True,
        scopes=("slack.member_joins.ingest",),
        user=None,
    ):
        principal = APIPrincipal.objects.create(
            kind=kind,
            name="Synthetic join callback",
            identity_snapshot=f"service:synthetic-join-{APIPrincipal.objects.count()}",
            user=user,
        )
        if permission:
            principal.permissions.add(_permission("ingest_member_joins"))
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic join token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=list(scopes),
            expires_at=timezone.now() + timedelta(hours=1),
        )
        return token.raw

    def person(self, name, *, email=None, verified=True):
        user = get_user_model().objects.create_user(
            username=name, email=email or f"dev+{name}@dtcdev.click"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def payload(self, **changes):
        self.counter += 1
        body: dict[str, Any] = {
            "workspace_id": WORKSPACE,
            "slack_user_id": f"UJOIN{self.counter:04d}",
            "event_id": f"Ev{self.counter:08d}",
            "event_time": str(_epoch(NOW)),
            "email": None,
        }
        body.update(changes)
        return body

    def post(self, body, *, token=None, content_type="application/json", raw=None):
        return self.client.post(
            URL,
            data=raw if raw is not None else json.dumps(body),
            content_type=content_type,
            HTTP_AUTHORIZATION=f"Bearer {token or self.token}",
        )

    def baseline(self, slack_user_id, *, captured_at=NOW - timedelta(days=1), state="active"):
        snapshot = RosterSnapshot.objects.filter(is_baseline=True).first()
        if snapshot is None:
            snapshot = RosterSnapshot.objects.create(
                workspace_id=WORKSPACE, captured_at=captured_at, complete=True, is_baseline=True
            )
        member = Membership.objects.create(slack_user_id=slack_user_id)
        RosterMember.objects.create(
            workspace_id=WORKSPACE,
            slack_user_id=slack_user_id,
            membership=member,
            slack_state=state,
            baseline_validated=state == "active",
            baseline_snapshot=snapshot,
            last_snapshot=snapshot,
            state_source="roster",
            state_recorded_at=captured_at,
        )
        return member

    def application(self, user, *, approved_at, state=Application.State.APPROVED, sponsor=None):
        return Application.objects.create(
            user=user,
            state=state,
            sponsor=sponsor,
            approval_source="staff" if approved_at else "",
            approved_at=approved_at,
        )

    def joined(self, **changes):
        response = self.post(self.payload(**changes))
        self.assertEqual(response.status_code, 201, response.content)
        return response.json(), MemberJoinEvent.objects.get(pk=response.json()["join_id"])

    # --- authentication and permission ---------------------------------------

    def test_missing_or_wrong_bearer_is_401_and_records_nothing(self):
        headers: tuple[dict[str, Any], ...] = ({}, {"HTTP_AUTHORIZATION": "Bearer dtca_v1_nope"})
        for header in headers:
            response = self.client.post(
                URL, data=json.dumps(self.payload()), content_type="application/json", **header
            )
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"]["code"], "authentication_required")
        self.assertFalse(MemberJoinEvent.objects.exists())

    def test_principal_without_permission_scope_or_service_kind_is_403(self):
        no_permission = self.credential(permission=False)
        other_scope = self.credential(scopes=("slack.joins.report",))
        staff = get_user_model().objects.create_user(
            username="human-principal", email="dev+human-principal@dtcdev.click", is_staff=True
        )
        human = self.credential(kind=APIPrincipal.Kind.HUMAN, user=staff)
        for token in (no_permission, other_scope, human):
            response = self.post(self.payload(), token=token)
            self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(MemberJoinEvent.objects.exists())

    def test_scope_is_service_only_and_needs_the_permission(self):
        service = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE, name="Synthetic", identity_snapshot="service:scope"
        )
        with self.assertRaises(PermissionError):
            normalize_scopes(("slack.member_joins.ingest",), principal=service)
        service.permissions.add(_permission("ingest_member_joins"))
        self.assertEqual(
            normalize_scopes(("slack.member_joins.ingest",), principal=service),
            ("slack.member_joins.ingest",),
        )

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(URL).status_code, 405)

    # --- schema --------------------------------------------------------------

    def test_strict_schema_rejects_bad_bodies_with_400(self):
        good = self.payload()
        cases = [
            {k: v for k, v in good.items() if k != "email"},
            {**good, "extra": 1},
            {**good, "slack_user_id": "not-a-member"},
            {**good, "workspace_id": 7},
            {**good, "event_id": "has space"},
            {**good, "event_time": True},
            {**good, "event_time": "yesterday"},
            {**good, "event_time": _epoch(timezone.now() + timedelta(days=2))},
            {**good, "event_time": 1},
            {**good, "email": "no-at-sign"},
            {**good, "email": 5},
            [good],
        ]
        for body in cases:
            with self.subTest(body=body):
                response = self.post(body)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(self.post(None, raw="{not json").status_code, 400)
        self.assertFalse(MemberJoinEvent.objects.exists())

    def test_numeric_and_string_event_times_are_accepted(self):
        _, first = self.joined(event_time=_epoch(NOW))
        _, second = self.joined(event_time=f"{_epoch(NOW)}.000200")
        self.assertEqual(first.event_time, NOW)
        self.assertEqual(second.event_time.replace(microsecond=0), NOW)

    def test_media_type_and_size_limits(self):
        self.assertEqual(self.post(self.payload(), content_type="text/plain").status_code, 415)
        big = self.payload(event_id="E" + "x" * 5000)
        self.assertEqual(self.post(big).status_code, 413)
        self.assertFalse(MemberJoinEvent.objects.exists())

    def test_workspace_mismatch_is_422_and_records_nothing(self):
        response = self.post(self.payload(workspace_id="TOTHER99"))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "workspace_mismatch")
        self.assertFalse(MemberJoinEvent.objects.exists())

    @override_settings(SLACK_WORKSPACE_ID="")
    def test_unconfigured_workspace_fails_closed(self):
        self.assertEqual(self.post(self.payload()).status_code, 503)
        self.assertFalse(MemberJoinEvent.objects.exists())

    def test_response_and_row_never_carry_the_email(self):
        user = self.person("privacy")
        body, join = self.joined(email=user.email)
        self.assertNotIn(user.email, json.dumps(body))
        self.assertNotIn("email", {key for key in body if key != "email_present"})
        self.assertTrue(join.email_present)
        self.assertEqual(join.matched_user_id, user.pk)
        for value in MemberJoinEvent.objects.values().get():
            self.assertNotIn("dtcdev", str(value))
        self.assertNotIn(user.email, repr(joins.parse_report(self.payload(email=user.email))))

    # --- idempotency ---------------------------------------------------------

    def test_same_event_twice_returns_200_with_the_stored_classification(self):
        body = self.payload(email="dev+nobody@dtcdev.click")
        first = self.post(body)
        second = self.post(body)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["status"], "duplicate")
        self.assertEqual(second.json()["classification"], first.json()["classification"])
        join = MemberJoinEvent.objects.get()
        self.assertEqual(join.redeliveries, 1)

    def test_same_member_with_a_different_event_is_not_reclassified(self):
        user = self.person("same-member")
        first = self.post(self.payload(slack_user_id="USAME001", email=user.email))
        self.assertEqual(first.json()["classification"], "outside_flow")
        # Approval appearing later must not change the stored classification.
        self.application(user, approved_at=NOW - timedelta(days=3))
        second = self.post(
            self.payload(slack_user_id="USAME001", email=user.email, event_id="EvOTHER01")
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["classification"], "outside_flow")
        self.assertEqual(MemberJoinEvent.objects.count(), 1)
        self.assertFalse(MemberJoinEvent.objects.filter(event_id="EvOTHER01").exists())

    @override_settings(MOD_API_URL=MOD_URL, MOD_API_TOKEN=MOD_TOKEN)
    def test_delayed_older_event_returns_existing_and_never_repeats_actions(self):
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            first = self.post(self.payload(slack_user_id="UDELAY01", email="dev+x@dtcdev.click"))
            delayed = self.post(
                self.payload(
                    slack_user_id="UDELAY01",
                    event_id="EvDELAYED",
                    event_time=_epoch(NOW - timedelta(hours=5)),
                )
            )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(delayed.status_code, 200)
        self.assertEqual(delayed.json()["ban_status"], "enqueued")
        enqueue.assert_called_once()

    def test_exact_redelivery_recovers_a_ban_request_missing_from_an_older_replica(self):
        body = self.payload(email="join-fixture@example.test")
        with mock.patch("slack_access.enforcement.enqueue"):
            initial = self.post(body).json()
        MemberJoinEvent.objects.filter(pk=initial["join_id"]).update(
            enforcement=MemberJoinEvent.Enforcement.NOT_REQUESTED, enforcement_requested_at=None
        )
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            response = self.post(body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["ban_status"], "enqueued")
            self.post(body)
        enqueue.assert_called_once()

    # --- classification ------------------------------------------------------

    def test_baseline_member_before_cutover(self):
        self.baseline("UBASE001")
        body, join = self.joined(
            slack_user_id="UBASE001", event_time=_epoch(NOW - timedelta(days=2))
        )
        self.assertEqual((body["classification"], body["intended_action"]), ("baseline", "none"))
        self.assertEqual(join.reason, "baseline_member")

    def test_baseline_member_reported_after_cutover_goes_to_review(self):
        self.baseline("UBASE002")
        body, _ = self.joined(slack_user_id="UBASE002")
        self.assertEqual(
            (body["classification"], body["reason"]), ("review", "baseline_after_cutover")
        )

    def test_approved_before_join_is_website_approved_and_reuses_the_join_path(self):
        voucher = Membership.objects.create(slack_user_id="UVOUCH01", user=self.person("voucher"))
        user = self.person("approved")
        application = self.application(user, approved_at=NOW - timedelta(hours=2), sponsor=voucher)
        application.redirect_digest = "a" * 64
        application.save()
        body, join = self.joined(slack_user_id="UAPPRV01", email=user.email.upper())
        self.assertEqual(
            (body["classification"], body["intended_action"], body["reason"]),
            ("website_approved", "none", "approved_before_join"),
        )
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.JOINED)
        self.assertEqual(application.joined_at, NOW)
        self.assertEqual(application.redirect_digest, "")
        member = Membership.objects.get(slack_user_id="UAPPRV01")
        self.assertEqual(member.user_id, user.pk)
        self.assertTrue(InvitationEdge.objects.filter(voucher=voucher, invitee=member).exists())
        self.assertEqual(
            JoinObservation.objects.get(slack_user_id="UAPPRV01").classification,
            "website_approved",
        )
        self.assertEqual(join.application_id, application.pk)

    def test_bound_membership_without_email_still_matches(self):
        user = self.person("bound")
        Membership.objects.create(slack_user_id="UBOUND01", user=user)
        self.application(user, approved_at=NOW - timedelta(hours=1))
        body, _ = self.joined(slack_user_id="UBOUND01", email=None)
        self.assertEqual(body["classification"], "website_approved")

    def test_approved_after_join_goes_to_review(self):
        user = self.person("late")
        application = self.application(user, approved_at=NOW + timedelta(minutes=5))
        body, _ = self.joined(email=user.email)
        self.assertEqual(
            (body["classification"], body["reason"], body["intended_action"]),
            ("review", "approved_after_join", "review"),
        )
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)

    def test_confirmed_member_without_an_approval_date_is_reviewed(self):
        user = self.person("manual-confirmation")
        Application.objects.create(user=user, state=Application.State.JOINED)
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            body, _ = self.joined(email=user.email)
        self.assertEqual(
            (body["classification"], body["reason"]), ("review", "approval_date_missing")
        )
        enqueue.assert_not_called()

    def test_previous_approval_is_reviewed_when_an_invite_renewal_is_pending(self):
        user = self.person("pending-renewal")
        Application.objects.create(
            user=user,
            state=Application.State.PENDING,
            approval_source=Application.VOUCH_APPROVAL,
            approved_at=NOW - timedelta(days=14),
        )
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            body, _ = self.joined(email=user.email)
        self.assertEqual((body["classification"], body["reason"]), ("review", "previous_approval"))
        enqueue.assert_not_called()

    def test_pending_or_missing_application_is_outside_flow(self):
        pending = self.person("pending")
        self.application(pending, approved_at=None, state=Application.State.PENDING)
        body, _ = self.joined(email=pending.email)
        self.assertEqual(
            (body["classification"], body["reason"]), ("outside_flow", "no_effective_approval")
        )
        body, _ = self.joined(email="dev+stranger@dtcdev.click")
        self.assertEqual(
            (body["classification"], body["reason"]), ("outside_flow", "no_dtc_identity")
        )

    def test_ambiguous_email_goes_to_review(self):
        first = self.person("ambiguous")
        self.person("ambiguous-other", email=first.email.upper())
        body, join = self.joined(email=first.email)
        self.assertEqual((body["classification"], body["reason"]), ("review", "ambiguous_identity"))
        self.assertTrue(join.identity_ambiguous)
        self.assertIsNone(join.matched_user_id)

    def test_identity_bound_to_another_slack_member_goes_to_review(self):
        user = self.person("elsewhere")
        Membership.objects.create(slack_user_id="UOTHER01", user=user)
        body, _ = self.joined(email=user.email)
        self.assertEqual(
            (body["classification"], body["reason"]), ("review", "identity_bound_elsewhere")
        )

    def test_missing_email_and_unverified_identity_go_to_review(self):
        body, join = self.joined(email=None)
        self.assertEqual((body["classification"], body["reason"]), ("review", "missing_email"))
        self.assertFalse(join.email_present)
        unverified = self.person("unverified", verified=False)
        body, _ = self.joined(email=unverified.email)
        self.assertEqual(
            (body["classification"], body["reason"]), ("review", "unverified_identity")
        )

    def test_banned_account_and_banned_member_are_outside_flow(self):
        user = self.person("banned")
        self.application(user, approved_at=NOW - timedelta(days=1), state=Application.State.BANNED)
        body, _ = self.joined(email=user.email)
        self.assertEqual(
            (body["classification"], body["reason"]), ("outside_flow", "banned_account")
        )
        member = self.baseline("UBANNED1")
        member.banned_at = NOW - timedelta(days=1)
        member.save()
        body, _ = self.joined(slack_user_id="UBANNED1", event_time=_epoch(NOW - timedelta(days=2)))
        self.assertEqual(
            (body["classification"], body["reason"]), ("outside_flow", "banned_member")
        )


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE)
class MemberJoinReportTests(TestCase):
    def setUp(self):
        self.staff = get_user_model().objects.create_user(
            username="join-reviewer", email="dev+join-reviewer@dtcdev.click", is_staff=True
        )
        EmailAddress.objects.create(
            user=self.staff, email=self.staff.email, verified=True, primary=True
        )
        self.staff.user_permissions.add(_permission("review_applications"))
        self.studio = authenticated_studio_client(self.staff)
        self.principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic join reviewer",
            identity_snapshot="service:synthetic-join-reviewer",
        )
        self.principal.permissions.add(_permission("review_applications"))
        token = generate_token()
        self.token = token.raw
        APICredential.objects.create(
            principal=self.principal,
            name="Synthetic join report",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=[
                "slack.member_joins.report",
                "slack.member_joins.outcome",
            ],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.joins = [
            self.join("UREPORT1", "outside_flow", "moderator_ban"),
            self.join("UREPORT2", "website_approved", "none"),
            self.join("UREPORT3", "review", "review"),
            self.join("UREPORT4", "outside_flow", "moderator_ban"),
        ]

    def join(self, slack_user_id, classification, action):
        return MemberJoinEvent.objects.create(
            event_id=f"Ev{slack_user_id}",
            workspace_id=WORKSPACE,
            slack_user_id=slack_user_id,
            event_time=NOW,
            classification=classification,
            reason="synthetic",
            intended_action=action,
            enforcement="not_requested",
        )

    def api(self, method, path, payload=None, key="synthetic-key"):
        headers: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}
        if method == "get":
            return self.client.get(path, data=payload or {}, **headers)
        return self.client.post(
            path,
            data=json.dumps(payload or {}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
            **headers,
        )

    def test_studio_outcome_recording_updates_agreement(self):
        page = self.studio.get(reverse("studio:slack-member-joins"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "UREPORT1")
        self.assertIn("no-store", page["Cache-Control"])
        for join, outcome in (
            (self.joins[0], "confirmed_bypass"),
            (self.joins[1], "confirmed_legitimate"),
            (self.joins[2], "confirmed_legitimate"),
            (self.joins[3], "confirmed_legitimate"),
        ):
            response = self.studio.post(
                reverse("studio:slack-member-join-outcome"),
                {"join_id": join.pk, "outcome": outcome, "idempotency_key": f"k-{join.pk}"},
            )
            self.assertEqual(response.status_code, 302, response.content)
        self.joins[0].refresh_from_db()
        self.assertEqual(self.joins[0].outcome, "confirmed_bypass")
        self.assertEqual(self.joins[0].outcome_recorded_by_id, self.staff.pk)
        report = self.api("get", "/api/v1/admin/slack/member-joins").json()
        self.assertEqual(
            report["agreement"],
            {
                "compared": 3,
                "agreed": 2,
                "would_ban_legitimate": 1,
                "missed_bypass": 0,
                "review_legitimate": 1,
                "review_bypass": 0,
                "unknown": 0,
                "unrecorded": 0,
            },
        )
        self.assertEqual(report["counts"]["classification"]["outside_flow"], 2)
        self.assertEqual(report["counts"]["intended_action"]["moderator_ban"], 2)
        self.assertEqual(report["counts"]["outcome"]["confirmed_legitimate"], 3)
        self.assertEqual([row["slack_user_id"] for row in report["joins"]][0], "UREPORT4")
        self.assertTrue(AuditEvent.objects.filter(action="slack.member_joins.outcome").exists())

    def test_api_outcome_validation_and_filters(self):
        target = self.joins[2]
        path = f"/api/v1/admin/slack/member-joins/{target.pk}/outcome"
        self.assertEqual(self.api("post", path, {"outcome": "maybe"}).status_code, 400)
        self.assertEqual(
            self.api("post", path, {"outcome": "unknown", "extra": 1}).status_code, 400
        )
        self.assertEqual(
            self.api(
                "post", "/api/v1/admin/slack/member-joins/999999/outcome", {"outcome": "unknown"}
            ).status_code,
            404,
        )
        response = self.api("post", path, {"outcome": "unknown"}, key="outcome-ok")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["outcome"], "unknown")
        replay = self.api("post", path, {"outcome": "unknown"}, key="outcome-ok")
        self.assertTrue(replay.json()["replayed"])
        filtered = self.api(
            "get", "/api/v1/admin/slack/member-joins", {"outcome": "unrecorded"}
        ).json()
        self.assertEqual(len(filtered["joins"]), 3)
        review = self.api(
            "get", "/api/v1/admin/slack/member-joins", {"classification": "review"}
        ).json()
        self.assertEqual([row["id"] for row in review["joins"]], [target.pk])
        page = self.api("get", "/api/v1/admin/slack/member-joins", {"limit": 2}).json()
        self.assertEqual(len(page["joins"]), 2)
        older = self.api(
            "get", "/api/v1/admin/slack/member-joins", {"after": page["next_after"]}
        ).json()
        self.assertEqual(len(older["joins"]), 2)

    def test_report_filters_join_and_timestamp_and_exports_the_same_decision(self):
        target = self.joins[1]
        url = "/api/v1/admin/slack/member-joins"
        self.assertEqual(self.api("get", url, {"since": "2026-12-11"}).status_code, 400)
        filters = {"join_id": target.pk, "since": NOW.isoformat()}
        response = self.api("get", url, filters)
        self.assertEqual(response.status_code, 200, response.content)
        report = response.json()
        self.assertEqual(report["status"], {"moderator_configured": False})
        self.assertEqual([row["id"] for row in report["joins"]], [target.pk])
        self.assertEqual(report["joins"][0]["classification"], "website_approved")
        for field in (
            "queued_at",
            "deactivated_at",
            "ban_delay_seconds",
            "pending_ban_age_seconds",
        ):
            self.assertIsNone(report["joins"][0][field])
        output = io.StringIO()
        call_command("slack_join_report", actor_id=self.staff.pk, stdout=output, **filters)
        self.assertEqual(json.loads(output.getvalue()), report)

    def test_ban_timing_in_api_cli_and_studio(self):
        queued_at = timezone.now().replace(microsecond=0) - timedelta(minutes=21)
        deactivated_at = queued_at + timedelta(minutes=12)
        pending, _, _, confirmed = self.joins
        pending.enforcement_requested_at = queued_at
        pending.save(update_fields=["enforcement_requested_at"])
        confirmed.enforcement_requested_at = queued_at
        confirmed.deactivation_confirmed_at = deactivated_at
        confirmed.save(update_fields=["enforcement_requested_at", "deactivation_confirmed_at"])

        with mock.patch(
            "slack_access.join_management.timezone.now",
            return_value=queued_at + timedelta(minutes=21),
        ):
            report = self.api("get", "/api/v1/admin/slack/member-joins").json()
            output = io.StringIO()
            call_command("slack_join_report", actor_id=self.staff.pk, stdout=output)
            page = self.studio.get(reverse("studio:slack-member-joins"))

        self.assertEqual(json.loads(output.getvalue()), report)
        rows = {row["id"]: row for row in report["joins"]}
        self.assertEqual(rows[pending.pk]["queued_at"], queued_at.isoformat())
        self.assertEqual(rows[pending.pk]["pending_ban_age_seconds"], 1260)
        self.assertIsNone(rows[pending.pk]["deactivated_at"])
        self.assertIsNone(rows[pending.pk]["ban_delay_seconds"])
        self.assertEqual(rows[confirmed.pk]["queued_at"], queued_at.isoformat())
        self.assertEqual(rows[confirmed.pk]["deactivated_at"], deactivated_at.isoformat())
        self.assertEqual(rows[confirmed.pk]["ban_delay_seconds"], 720)
        self.assertIsNone(rows[confirmed.pk]["pending_ban_age_seconds"])
        self.assertContains(page, "Pending for 1260 s")
        self.assertContains(page, "(720 s after queueing)")

    def test_cli_records_an_idempotent_outcome_for_one_join(self):
        target = self.joins[1]
        options = {
            "actor_id": self.staff.pk,
            "join_id": target.pk,
            "record_outcome": "confirmed_legitimate",
            "idempotency_key": "test-outcome",
        }
        for expected in (False, True):
            output = io.StringIO()
            call_command("slack_join_report", stdout=output, **options)
            self.assertEqual(json.loads(output.getvalue())["replayed"], expected)
        target.refresh_from_db()
        self.assertEqual(target.outcome, MemberJoinEvent.Outcome.LEGITIMATE)

    def test_report_requires_review_permission(self):
        other = get_user_model().objects.create_user(
            username="no-perm", email="dev+no-perm@dtcdev.click", is_staff=True
        )
        EmailAddress.objects.create(user=other, email=other.email, verified=True, primary=True)
        client = authenticated_studio_client(other)
        self.assertEqual(client.get(reverse("studio:slack-member-joins")).status_code, 403)

    def test_callback_report_render_rides_standby_after_list_audit(self):
        """GET /studio/slack/joins/callback/ renders from the standby with lag.

        The report audit writes one AuditEvent row that nothing below reads
        back. The render must ride the standby anyway instead of waiting for
        the standby to replay the fresh audit LSN (which with healthy lag
        almost always reports unreplayed and would pin the render to the
        remote primary over WireGuard). post_write is inert when the request
        arrived pinned or runs in a transaction, so those stay on primary.
        """

        from unittest.mock import patch

        from slack_access import join_studio_views

        original = join_studio_views.post_write_standby_reads
        with (
            patch("core.db_router.primary_wal_lsn", return_value="16/B374D848"),
            patch("core.db_router.replica_has_replayed", return_value=False),
            patch.object(
                join_studio_views, "post_write_standby_reads", wraps=original
            ) as post_write_spy,
        ):
            response = self.studio.get(reverse("studio:slack-member-joins"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "UREPORT1")
        self.assertEqual(post_write_spy.call_count, 1)


class CallbackCredentialCommandTests(TestCase):
    def test_issues_a_scoped_service_token_once_and_rotates(self):
        out, err = io.StringIO(), io.StringIO()
        call_command("slack_join_callback_credential", stdout=out, stderr=err)
        token = out.getvalue().strip()
        self.assertTrue(token.startswith("dtca_v1_"))
        self.assertNotIn(token, err.getvalue())
        principal = APIPrincipal.objects.get(identity_snapshot="service:dapier-slack-member-joins")
        self.assertEqual(principal.kind, APIPrincipal.Kind.SERVICE)
        self.assertEqual(
            list(principal.permissions.values_list("codename", flat=True)),
            ["ingest_member_joins"],
        )
        credential = principal.credentials.get()
        self.assertEqual(credential.scopes, ["slack.member_joins.ingest"])
        self.assertLess(credential.expires_at, timezone.now() + timedelta(days=90))
        for event in AuditEvent.objects.all():
            self.assertNotIn(token, json.dumps([event.metadata, event.changes]))
        with override_settings(SLACK_WORKSPACE_ID=WORKSPACE):
            response = self.client.post(
                URL,
                data=json.dumps(
                    {
                        "workspace_id": WORKSPACE,
                        "slack_user_id": "UCMD0001",
                        "event_id": "EvCMD0001",
                        "event_time": _epoch(NOW),
                        "email": None,
                    }
                ),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(response.status_code, 201, response.content)
        call_command(
            "slack_join_callback_credential", "--revoke-previous", stdout=io.StringIO(), stderr=err
        )
        self.assertEqual(APIPrincipal.objects.filter(kind="service").count(), 1)
        credential.refresh_from_db()
        self.assertIsNotNone(credential.revoked_at)
        self.assertEqual(principal.credentials.filter(revoked_at=None).count(), 1)


class MemberJoinCapabilityTests(TestCase):
    def test_capabilities_bind_studio_runtime_routes_and_openapi(self):
        from django.urls import resolve

        from management_api.openapi import generate_document
        from management_api.parity import parity_errors
        from management_registry import CAPABILITY_REGISTRY
        from slack_access import join_management

        document = generate_document()
        for key, service in {
            "slack.member_joins.report": join_management.member_join_report,
            "slack.member_joins.outcome": join_management.record_outcome,
        }.items():
            capability = CAPABILITY_REGISTRY.require(key)
            self.assertIs(capability.service, service)
            callback = resolve(reverse(capability.studio.route)).func
            self.assertEqual(callback.__module__, "slack_access.join_studio_views")
            route = capability.admin_api.route.removeprefix("/api/v1/admin")
            self.assertEqual(
                document["paths"][route][capability.admin_api.method.lower()]["operationId"], key
            )
        self.assertFalse(parity_errors())
