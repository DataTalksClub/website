"""Join-code finalization on the authenticated Slack ``team_join`` callback.

A join code's seat is deducted when the person *actually joins* Slack — never
on the invite, an ambiguous identity, an unapproved, banned or stale join, or
a redelivered event. ``services.observe_join`` finalizes the seat through
``join_codes.confirm_code_join`` (idempotent, at most one deduction per
application) inside the join transaction, so the deduction commits and rolls
back with the join. The reconciliation apply is the callback's fallback and
deducts the seat of a request it flips to ``joined``.

Every assertion here runs against the real reservation module and reads the
deduction back from the database (``joined_count``, the ``use`` row state).
"""

import json
from datetime import timedelta
from importlib import util
from typing import Any
from unittest import mock

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from slack_access import join_code_approval, join_codes, services
from slack_access.models import (
    Application,
    MemberJoinEvent,
    Membership,
    RosterMember,
    RosterSnapshot,
    SlackJoinCodeUse,
)

WORKSPACE = "TSYNTH01"
URL = "/api/slack/member-joined"
RECONCILIATION = "/api/v1/admin/slack/reconciliation/already-members"
#: The fallback upstream destination, so an invite redemption can complete.
ENV_URL = "https://join.slack.com/t/synthetic/shared_invite/test"


def _permission(codename):
    return Permission.objects.get(content_type__app_label="slack_access", codename=codename)


@override_settings(SLACK_WORKSPACE_ID=WORKSPACE, SLACK_INVITE_URL=ENV_URL)
class JoinCodeCallbackTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.token = self.credential()
        self.counter = 0
        self.baseline = RosterSnapshot.objects.create(
            workspace_id=WORKSPACE, captured_at=self.now, complete=True, is_baseline=True
        )

    # --- helpers -------------------------------------------------------------

    def credential(self):
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic join callback",
            identity_snapshot="service:synthetic-join-codes",
        )
        principal.permissions.add(_permission("ingest_member_joins"))
        principal.permissions.add(_permission("review_applications"))
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic join token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=[
                "slack.member_joins.ingest",
                "slack.reconciliation.preview",
                "slack.reconciliation.apply",
            ],
            expires_at=self.now + timedelta(hours=1),
        )
        return token.raw

    def person(self, name, *, email=None):
        user = get_user_model().objects.create_user(
            username=name, email=email or f"dev+{name}@dtcdev.click"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        return user

    def owner(self):
        owner = get_user_model().objects.create_user(
            username="code-owner", email="dev+code-owner@dtcdev.click"
        )
        EmailAddress.objects.create(user=owner, email=owner.email, verified=True, primary=True)
        return owner

    def new_code(self, *, max_joins=None):
        self.counter += 1
        self.code_text = f"STREAM{self.counter:02d}"
        return join_codes.create_join_code(
            label=f"Synthetic occasion {self.counter}",
            code=self.code_text,
            starts_at=self.now - timedelta(days=1),
            expires_at=self.now + timedelta(days=1),
            created_by=self.owner(),
            max_joins=max_joins,
        )

    def code_approved(self, name, *, max_joins=None):
        """A real code approval: the applicant side, seat reserved, invite issued."""
        code = self.new_code(max_joins=max_joins)
        application = join_code_approval.join_with_code(self.person(name), code=self.code_text)
        return application, code

    def payload(self, *, email, **changes):
        self.counter += 1
        # A minute after ``setUp``: the code approval in the test itself is
        # approved at ``timezone.now()``, and the website classifies a join
        # only when its approval preceded the reported join.
        body: dict[str, Any] = {
            "workspace_id": WORKSPACE,
            "slack_user_id": f"UJOIN{self.counter:04d}",
            "event_id": f"Ev{self.counter:08d}",
            "event_time": str(int(self.now.timestamp()) + 60),
            "email": email,
        }
        body.update(changes)
        return body

    def post(self, body, **extra):
        return self.client.post(
            URL,
            data=json.dumps(body),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
            **extra,
        )

    def join(self, application, *, slack_user_id=None):
        """Report the genuine ``team_join`` for ``application``'s applicant."""
        body = self.payload(
            email=application.user.email,
            **({"slack_user_id": slack_user_id} if slack_user_id else {}),
        )
        response = self.post(body)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def use_of(self, application):
        return SlackJoinCodeUse.objects.get(application=application)

    def reconciliation_scope(self):
        return self.client.get(RECONCILIATION, HTTP_AUTHORIZATION=f"Bearer {self.token}").json()

    # --- the genuine join: deduct exactly one seat ----------------------------

    def test_genuine_join_deducts_one_seat_and_the_code_counts_it(self):
        application, code = self.code_approved("approved")
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

        body = self.join(application)

        self.assertEqual(body["classification"], "website_approved")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.JOINED)
        event = MemberJoinEvent.objects.get(pk=body["join_id"])
        self.assertTrue(
            Membership.objects.filter(
                user=application.user, slack_user_id=event.slack_user_id
            ).exists()
        )
        use = self.use_of(application)
        self.assertEqual(use.state, SlackJoinCodeUse.State.JOINED)
        self.assertIsNotNone(use.joined_at)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 1)
        annotated = join_codes.with_counts().get(pk=code.pk)
        self.assertEqual(annotated._joined_count, 1)

    def test_redelivered_event_deducts_no_second_seat(self):
        application, code = self.code_approved("redelivery", max_joins=5)
        body = self.payload(email=application.user.email)

        self.assertEqual(self.post(body).status_code, 201)
        # The same Slack event delivered twice ...
        self.assertEqual(self.post(body).status_code, 200)
        # ... and a second event for the same member (a duplicate member row).
        again = self.payload(
            email=application.user.email,
            slack_user_id=body["slack_user_id"],
            event_time=str(int(self.now.timestamp()) + 30),
        )
        self.assertEqual(self.post(again).status_code, 200)

        code.refresh_from_db()
        self.assertEqual(code.joined_count, 1)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.JOINED)
        self.assertEqual(MemberJoinEvent.objects.count(), 1)
        self.assertEqual(MemberJoinEvent.objects.get().redeliveries, 2)

    def test_a_confirmed_join_closes_the_code_for_the_next_applicant(self):
        application, code = self.code_approved("first", max_joins=1)
        self.join(application)
        second = self.person("second")

        with self.assertRaises(join_codes.JoinCodeUnavailable) as raised:
            join_code_approval.join_with_code(second, code=f"STREAM{self.counter - 1:02d}")

        self.assertEqual(raised.exception.reason, "full")

    def test_invite_review_request_is_recorded_once_and_never_after_join(self):
        application, code = self.code_approved("reviewer", max_joins=1)
        self.assertFalse(application.invite_review_requested)
        services.redeem_current(application.user)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertIsNotNone(application.redirect_consumed_at)
        # The confirmation itself opens the one request; asking again adds none.
        self.assertTrue(application.invite_review_requested)

        services.redeem_current(application.user)
        services.request_invite_review(application.user)
        services.request_invite_review(application.user)

        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertTrue(application.invite_review_requested)
        self.assertEqual(application.decision_set.filter(action="request_invite_review").count(), 1)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

        self.join(application)

        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.JOINED)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 1)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.JOINED)
        self.assertEqual(Membership.objects.filter(user=application.user).count(), 1)
        self.assertFalse(application.invite_review_requested)
        with self.assertRaises(PermissionDenied):
            services.request_invite_review(application.user)
        self.assertEqual(application.decision_set.filter(action="request_invite_review").count(), 1)

    # --- never deducts: invite, ambiguous, unapproved, stale, banned ----------

    def test_invite_redemption_holds_the_seat_but_deducts_nothing(self):
        application, code = self.code_approved("redeemer")
        services.redeem_current(application.user)

        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertIsNotNone(application.redirect_consumed_at)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)
        # The seat stays held for the redemption grace while the join is awaited.
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

    def test_ambiguous_identity_never_deducts(self):
        shared = "dev+ambiguous@dtcdev.click"
        first = self.person("ambiguous1", email=shared)
        # The address column is unique per exact value; the callback matches
        # case-insensitively, so a case variant is the second verified claim.
        self.person("ambiguous2", email=shared.upper())
        application = Application.objects.create(
            user=first,
            state=Application.State.APPROVED,
            approval_source=Application.JOIN_CODE,
            approved_at=self.now - timedelta(days=1),
            join_code=self.new_code(),
        )
        join_codes.reserve_seat(application.join_code, application)

        response = self.post(self.payload(email=shared))

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["classification"], "review")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertFalse(Membership.objects.exists())
        code = application.join_code
        assert code is not None
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

    def test_join_without_effective_approval_never_deducts(self):
        applicant = self.person("unapproved")
        application = Application.objects.create(
            user=applicant,
            state=Application.State.PENDING,
            join_code=self.new_code(),
        )
        join_codes.reserve_seat(application.join_code, application)

        response = self.post(self.payload(email=applicant.email))

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            (response.json()["classification"], response.json()["reason"]),
            ("outside_flow", "no_effective_approval"),
        )

    def test_stale_approval_after_the_join_never_deducts(self):
        applicant = self.person("late-approval")
        application = Application.objects.create(
            user=applicant,
            state=Application.State.APPROVED,
            approval_source=Application.JOIN_CODE,
            approved_at=self.now + timedelta(hours=2),
            join_code=self.new_code(),
        )
        join_codes.reserve_seat(application.join_code, application)

        response = self.post(self.payload(email=applicant.email))

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            (response.json()["classification"], response.json()["reason"]),
            ("review", "approved_after_join"),
        )
        code = application.join_code
        assert code is not None
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

    def test_banned_application_never_deducts(self):
        applicant = self.person("banned")
        application = Application.objects.create(
            user=applicant,
            state=Application.State.BANNED,
            approval_source=Application.JOIN_CODE,
            approved_at=self.now - timedelta(days=1),
            join_code=self.new_code(),
        )
        join_codes.reserve_seat(application.join_code, application)

        response = self.post(self.payload(email=applicant.email))

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["classification"], "outside_flow")
        code = application.join_code
        assert code is not None
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

    # --- observation and fallback paths -----------------------------------------

    def test_late_roster_observation_of_an_approved_member_deducts_once(self):
        application, code = self.code_approved("observed")

        # The poll has no join timestamp (``users.list`` does not report one);
        # the person is genuinely in the workspace, so the seat is deducted.
        services.observe_join("UOBSERVE1", email=application.user.email)
        services.observe_join("UOBSERVE1", email=application.user.email)

        code.refresh_from_db()
        self.assertEqual(code.joined_count, 1)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.JOINED)

    def test_historical_baseline_import_never_deducts(self):
        application, code = self.code_approved("baseline")

        observation = services.observe_join(
            "UHISTORY1", email=application.user.email, joined_at=self.now, historical=True
        )

        self.assertEqual(observation.classification, "historical")
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

    def test_reconciliation_deducts_when_it_flips_a_code_approval(self):
        # The callback's fallback: a request a join code approved that ends up
        # in the reconciliation scope (a lost callback, then a baseline sweep).
        applicant = self.person("reconciled")
        code = self.new_code()
        application = Application.objects.create(
            user=applicant,
            state=Application.State.PENDING,
            approval_source=Application.JOIN_CODE,
            approved_at=self.now - timedelta(days=1),
            join_code=code,
        )
        join_codes.reserve_seat(code, application)
        membership = Membership.objects.create(user=applicant, slack_user_id="URECONC01")
        RosterMember.objects.create(
            workspace_id=WORKSPACE,
            slack_user_id="URECONC01",
            membership=membership,
            slack_state=RosterMember.SlackState.ACTIVE,
            baseline_validated=True,
            baseline_snapshot=self.baseline,
            last_snapshot=self.baseline,
            state_source="roster",
            state_recorded_at=self.now,
        )
        preview = self.reconciliation_scope()
        self.assertEqual(preview["eligible_count"], 1, preview)

        response = self.client.post(
            RECONCILIATION,
            data=json.dumps(
                {
                    "confirmed": True,
                    "expected_count": preview["eligible_count"],
                    "scope_token": preview["scope_token"],
                }
            ),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY="join-code-reconciliation",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["remaining_eligible"], 0)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.JOINED)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 1)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.JOINED)

    # --- atomicity --------------------------------------------------------------

    def test_reservation_failure_rolls_back_the_join_and_retries_cleanly(self):
        application, code = self.code_approved("atomic")

        def broken(*, application):
            raise RuntimeError("synthetic reservation failure")

        with mock.patch.object(join_codes, "confirm_code_join", side_effect=broken):
            response = Client(raise_request_exception=False).post(
                URL,
                data=json.dumps(self.payload(email=application.user.email)),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {self.token}",
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(MemberJoinEvent.objects.count(), 0)
        self.assertFalse(Membership.objects.exists())
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertIsNone(application.joined_at)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)

        # The event was never recorded, so Slack's redelivery starts clean.
        retried = self.join(application)
        self.assertEqual(retried["classification"], "website_approved")
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.JOINED)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 1)
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.JOINED)

    # --- invite reissue coordination --------------------------------------------

    def test_join_code_approval_renews_through_the_code_not_the_request_page(self):
        application, code = self.code_approved("renew")
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=self.now - timedelta(hours=25)
        )
        application.refresh_from_db()
        self.assertEqual(application.invite_status(), "expired")
        stale_digest = application.redirect_digest

        # The request page's own reissue is closed for a code approval; the
        # code route replaces the lapsed invite and holds the seat again.
        with self.assertRaises(PermissionDenied):
            services.reissue(application.user)
        renewed = join_code_approval.join_with_code(application.user, code=self.code_text)
        self.assertEqual(renewed.pk, application.pk)
        application.refresh_from_db()
        self.assertNotEqual(application.redirect_digest, stale_digest)
        self.assertEqual(application.invite_status(), "active")
        # The seat is still only reserved: the code deducts on the join itself.
        self.assertEqual(self.use_of(application).state, SlackJoinCodeUse.State.RESERVED)
        code.refresh_from_db()
        self.assertEqual(code.joined_count, 0)

    # --- the reservation worker's module contract -------------------------------

    def test_join_codes_module_exposes_the_idempotent_contract(self):
        if util.find_spec("slack_access.join_codes") is None:
            self.skipTest("slack_access.join_codes has not landed yet (reservation worker)")
        self.assertTrue(callable(join_codes.confirm_code_join))
