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
from core.audit import AuditWriteContext
from core.models import AuditEvent, OperationalSetting
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import normalize_scopes
from management_auth.tokens import encode_secret, generate_token
from slack_access import join_settings, joins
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
            who="Synthetic who",
            work="Synthetic work",
            what="Synthetic what",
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
        with (
            mock.patch("slack_access.enforcement.enqueue") as enqueue,
            mock.patch.object(
                join_settings,
                "current_mode",
                return_value=join_settings.JoinMode("enforce", NOW - timedelta(days=1), 2),
            ),
        ):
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
        self.assertEqual(delayed.json()["enforcement"], "enqueued")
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

    def test_approved_after_join_is_outside_flow(self):
        user = self.person("late")
        application = self.application(user, approved_at=NOW + timedelta(minutes=5))
        body, _ = self.joined(email=user.email)
        self.assertEqual(
            (body["classification"], body["reason"], body["intended_action"]),
            ("outside_flow", "approved_after_join", "moderator_ban"),
        )
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)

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

    # --- mode ----------------------------------------------------------------

    def test_observe_mode_records_intent_and_takes_no_action(self):
        user = self.person("observe")
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            body, join = self.joined(email=user.email)
        self.assertEqual(body["mode"], "observe")
        self.assertEqual(body["intended_action"], "moderator_ban")
        self.assertEqual(join.enforcement, "observed")
        enqueue.assert_not_called()
        self.assertFalse(Membership.objects.filter(slack_user_id=join.slack_user_id).exists())
        self.assertFalse(JoinObservation.objects.exists())

    @override_settings(MOD_API_URL=MOD_URL, MOD_API_TOKEN=MOD_TOKEN)
    def test_enforce_mode_is_prospective_and_calls_the_hook_once(self):
        join_settings.set_mode(
            "enforce", expected_revision=0, source="test", context=AuditWriteContext()
        )
        since = join_settings.current_mode().enforced_since
        assert since is not None
        self.baseline("UBASE009", captured_at=since - timedelta(days=1))
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            earlier, early = self.joined(
                email="dev+early@dtcdev.click", event_time=_epoch(since - timedelta(minutes=1))
            )
            later, late = self.joined(
                email="dev+late@dtcdev.click", event_time=_epoch(since + timedelta(seconds=1))
            )
            baseline, _ = self.joined(
                slack_user_id="UBASE009", event_time=_epoch(since - timedelta(hours=2))
            )
            review, _ = self.joined(email=None, event_time=_epoch(since + timedelta(seconds=2)))
            # A redelivery of the enforced join never calls the hook again.
            self.post(self.payload(slack_user_id=late.slack_user_id, event_id=late.event_id))
        self.assertEqual(earlier["enforcement"], "before_cutover")
        self.assertEqual(later["enforcement"], "enqueued")
        self.assertEqual(baseline["enforcement"], "not_applicable")
        self.assertEqual(review["enforcement"], "not_applicable")
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.args[0].pk, late.pk)
        self.assertIsNotNone(late.enforcement_requested_at)
        self.assertIsNone(early.enforcement_requested_at)

    @override_settings(MOD_API_URL=MOD_URL, MOD_API_TOKEN=MOD_TOKEN)
    def test_enforce_start_survives_resave_and_resets_after_observe(self):
        def save(mode):
            return join_settings.set_mode(
                mode,
                expected_revision=join_settings.current_mode().revision,
                source="test",
                context=AuditWriteContext(),
            )

        first = save("enforce").enforced_since
        assert first is not None
        with mock.patch(
            "django.utils.timezone.now", return_value=timezone.now() + timedelta(hours=3)
        ):
            resaved = save("enforce")
        # Re-saving enforce keeps the original start: no silent gap.
        self.assertEqual(resaved.mode, "enforce")
        self.assertEqual(resaved.enforced_since, first)
        # A join made after the first start but delivered late is still enforced.
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            body, _ = self.joined(
                email="dev+delayed@dtcdev.click", event_time=_epoch(first + timedelta(minutes=1))
            )
        self.assertEqual(body["enforcement"], "enqueued")
        enqueue.assert_called_once()
        # Observe clears the start; the next enforce sets a new, later one.
        self.assertIsNone(save("observe").enforced_since)
        with mock.patch(
            "django.utils.timezone.now", return_value=timezone.now() + timedelta(hours=5)
        ):
            again = save("enforce").enforced_since
        assert again is not None
        self.assertGreater(again, first + timedelta(hours=4))
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            body, _ = self.joined(
                email="dev+between@dtcdev.click", event_time=_epoch(first + timedelta(minutes=30))
            )
        self.assertEqual(body["enforcement"], "before_cutover")
        enqueue.assert_not_called()

    def test_enforce_is_rejected_while_enforcement_is_not_connected(self):
        from slack_access import enforcement

        self.assertFalse(enforcement.connected())  # Moderator is not configured.
        with self.assertRaises(enforcement.EnforcementNotConnected):
            join_settings.set_mode(
                "enforce", expected_revision=0, source="test", context=AuditWriteContext()
            )
        self.assertEqual(join_settings.current_mode().mode, "observe")
        self.assertFalse(OperationalSetting.objects.filter(key=join_settings.KEY).exists())
        # A stored enforce value (written outside the service) still acts on nothing.
        OperationalSetting.objects.create(
            key=join_settings.KEY, value_type="string", value="enforce", source="test", revision=1
        )
        with mock.patch("slack_access.enforcement.enqueue") as enqueue:
            body, _ = self.joined(email="dev+unconnected@dtcdev.click")
        self.assertEqual(body["enforcement"], "observed")
        enqueue.assert_not_called()

    def test_mode_setting_defaults_to_observe_and_rejects_other_values(self):
        self.assertEqual(join_settings.current_mode().mode, "observe")
        OperationalSetting.objects.create(
            key=join_settings.KEY,
            value_type="string",
            value="sometimes",
            source="test",
            revision=1,
        )
        self.assertEqual(join_settings.current_mode().mode, "observe")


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
        self.principal.permissions.add(
            _permission("review_applications"), _permission("manage_join_enforcement")
        )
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
                "slack.member_joins.mode",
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
            mode="observe",
            enforcement="observed",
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
        self.assertContains(page, "Observe: the intended action is recorded")
        self.assertNotContains(page, "Switch to enforce")  # No mode permission.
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

    @override_settings(MOD_API_URL=MOD_URL, MOD_API_TOKEN=MOD_TOKEN)
    def test_mode_switch_needs_its_own_permission_and_a_current_revision(self):
        response = self.studio.post(
            reverse("studio:slack-member-join-mode"),
            {
                "mode": "enforce",
                "expected_revision": "0",
                "confirmed": "true",
                "idempotency_key": "m",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.staff.user_permissions.add(_permission("manage_join_enforcement"))
        unconfirmed = self.studio.post(
            reverse("studio:slack-member-join-mode"),
            {"mode": "enforce", "expected_revision": "0", "idempotency_key": "m0"},
        )
        self.assertEqual(unconfirmed.status_code, 400)
        page = self.studio.get(reverse("studio:slack-member-joins"))
        self.assertContains(page, "Switch to enforce")
        response = self.studio.post(
            reverse("studio:slack-member-join-mode"),
            {
                "mode": "enforce",
                "expected_revision": "0",
                "confirmed": "true",
                "idempotency_key": "m1",
            },
        )
        self.assertEqual(response.status_code, 302, response.content)
        self.assertEqual(join_settings.current_mode().mode, "enforce")
        self.assertTrue(
            AuditEvent.objects.filter(
                action="core.operational_setting.set", target_label=join_settings.KEY
            ).exists()
        )
        stale = self.api(
            "post",
            "/api/v1/admin/slack/member-joins/mode",
            {"mode": "observe", "expected_revision": 0},
        )
        self.assertEqual(stale.status_code, 409)
        back = self.api(
            "post",
            "/api/v1/admin/slack/member-joins/mode",
            {"mode": "observe", "expected_revision": 1},
            key="mode-back",
        )
        self.assertEqual(back.status_code, 200, back.content)
        self.assertEqual(back.json()["mode"], "observe")
        self.assertEqual(join_settings.current_mode().mode, "observe")

    def test_enforce_is_rejected_by_studio_and_api_while_not_connected(self):
        from slack_access import enforcement

        self.staff.user_permissions.add(_permission("manage_join_enforcement"))
        page = self.studio.get(reverse("studio:slack-member-joins"))
        self.assertContains(page, enforcement.NOT_CONNECTED_MESSAGE)
        self.assertContains(page, "disabled")
        self.assertNotContains(page, "go to enforcement")
        self.assertNotContains(page, "I compared the checks")
        html = self.studio.post(
            reverse("studio:slack-member-join-mode"),
            {
                "mode": "enforce",
                "expected_revision": "0",
                "confirmed": "true",
                "idempotency_key": "x",
            },
        )
        self.assertEqual(html.status_code, 409)
        api = self.api(
            "post",
            "/api/v1/admin/slack/member-joins/mode",
            {"mode": "enforce", "expected_revision": 0},
        )
        self.assertEqual(api.status_code, 409)
        self.assertEqual(api.json()["error"]["code"], "enforcement_not_connected")
        self.assertEqual(api.json()["error"]["message"], enforcement.NOT_CONNECTED_MESSAGE)
        report = self.api("get", "/api/v1/admin/slack/member-joins").json()
        self.assertEqual(report["mode"]["mode"], "observe")
        self.assertFalse(report["mode"]["enforcement_connected"])
        self.assertEqual(join_settings.current_mode().mode, "observe")

    def test_report_requires_review_permission(self):
        other = get_user_model().objects.create_user(
            username="no-perm", email="dev+no-perm@dtcdev.click", is_staff=True
        )
        EmailAddress.objects.create(user=other, email=other.email, verified=True, primary=True)
        client = authenticated_studio_client(other)
        self.assertEqual(client.get(reverse("studio:slack-member-joins")).status_code, 403)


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
            "slack.member_joins.mode": join_management.set_mode,
        }.items():
            capability = CAPABILITY_REGISTRY.require(key)
            self.assertIs(capability.service, service)
            callback = resolve(reverse(capability.studio.route)).func
            self.assertEqual(callback.__module__, "slack_access.join_studio_views")
            route = capability.admin_api.route.removeprefix("/api/v1/admin")
            self.assertEqual(
                document["paths"][route][capability.admin_api.method.lower()]["operationId"], key
            )
        self.assertEqual(
            CAPABILITY_REGISTRY.require("slack.member_joins.mode").django_permission,
            "slack_access.manage_join_enforcement",
        )
        self.assertFalse(parity_errors())
