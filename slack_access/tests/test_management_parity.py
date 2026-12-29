"""Real bearer and staff HTML requests share approval and moderation contracts."""

import json
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from core.models import AuditEvent, IdempotencyRecord
from management_api.openapi import generate_document
from management_api.parity import parity_errors
from management_auth import rate_counters
from management_auth.constants import SLACK_STAFF_APPROVAL_SCOPE
from management_auth.models import APICredential, APIPrincipal
from management_auth.tokens import encode_secret, generate_token
from management_registry import CAPABILITY_REGISTRY
from slack_access import branch_management, management_services, services
from slack_access.models import (
    Application,
    Decision,
    InvitationEdge,
    InviteDestination,
    JoinObservation,
    LinkedInEvidence,
    Membership,
)


class ManagementParityTests(TestCase):
    def person(self, suffix, *, staff=False):
        user = get_user_model().objects.create_user(
            username=f"parity-{suffix}",
            email=f"dev+parity-{suffix}@dtcdev.click",
            is_staff=staff,
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        return user

    def application(self, suffix):
        from slack_access import request_details

        application = Application.objects.create(
            user=self.person(suffix),
            sponsor=self.sponsor,
        )
        request_details.save_profile(
            application.user, {"about_me": "Synthetic questionnaire canary"}
        )
        return application

    def setUp(self):
        self.staff = self.person("staff", staff=True)
        self.enterContext(override_settings(SLACK_STAFF_APPROVER_EMAIL=self.staff.email))
        self.permissions = list(
            Permission.objects.filter(
                content_type__app_label="slack_access",
                codename__in=["review_applications", "ban_members", "manage_invite_destination"],
            )
        )
        self.staff.user_permissions.add(*self.permissions)
        self.studio = authenticated_studio_client(self.staff)
        self.principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic Slack reviewer",
            identity_snapshot="service:synthetic-slack-reviewer",
        )
        self.principal.permissions.add(*self.permissions)
        token = generate_token()
        self.token = token.raw
        self.credential = APICredential.objects.create(
            principal=self.principal,
            name="Synthetic Slack API token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=[
                "slack.applications.list",
                "slack.applications.review",
                "slack.applications.linkedin_review",
                "slack.applications.approve_batch",
                "slack.applications.linkedin_verify_batch",
                "slack.branches.preview",
                "slack.branches.suspend",
                "slack.members.slack_status",
                "slack.joins.report",
                "slack.destination.status",
                "slack.destination.rotate",
            ],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.sponsor = Membership.objects.create(
            user=self.person("sponsor"), slack_user_id="UPARITY1"
        )

    def use_human_credential(self, user, *, approval=None):
        principal, _ = APIPrincipal.objects.get_or_create(
            kind=APIPrincipal.Kind.HUMAN,
            user=user,
            defaults={
                "name": "Synthetic human reviewer",
                "identity_snapshot": f"human:{user.pk}",
            },
        )
        principal.permissions.add(*self.permissions)
        if approval is not None:
            principal.permissions.add(approval)
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic human bearer",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=["slack.applications.review"]
            + ([SLACK_STAFF_APPROVAL_SCOPE] if approval is not None else []),
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.token = token.raw
        return principal

    def api(self, method, path, payload=None, *, key="synthetic-command", bearer=True):
        extra: dict[str, Any] = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"} if bearer else {}
        if method == "get":
            return self.client.get(path, data=payload or {}, **extra)
        return self.client.post(
            path,
            data=json.dumps(payload or {}),
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
            **extra,
        )

    def review_api(self, application, **changes):
        return self.api(
            "post",
            f"/api/v1/admin/slack/applications/{application.public_id}/review",
            {"action": "approve", "expected_state": "pending", **changes},
        )

    def review_html(self, application, **changes):
        return self.studio.post(
            reverse("studio:slack-review-action"),
            {
                "application_id": str(application.public_id),
                "action": "approve",
                "expected_state": "pending",
                "idempotency_key": "synthetic-html-command",
                **changes,
            },
        )

    def batch(self, endpoint, ids, *, key, **fields):
        return self.api(
            "post",
            f"/api/v1/admin/slack/applications/{endpoint}",
            {"application_ids": ids, **fields},
            key=key,
        )

    def linkedin_application(self, suffix):
        application = Application.objects.create(user=self.person(suffix))
        services.submit_linkedin(
            application.user,
            profile_url="https://www.linkedin.com/in/synthetic-person",
            post_url="https://www.linkedin.com/posts/synthetic-evidence",
        )
        return application

    def test_hundred_linkedin_reviews_and_approvals_use_ten_write_units(self):
        applications = [self.linkedin_application(f"batch-{index}") for index in range(100)]
        ids = [str(application.public_id) for application in applications]
        checklist = dict.fromkeys(services.LINKEDIN_CHECKLIST, True)
        # Pin the cache window so a wall-clock boundary cannot refill the budget.
        with patch.object(rate_counters, "window", return_value=(1, 60)):
            verified = self.batch(
                "linkedin-verify-batch", ids, key="verify-hundred", checklist=checklist
            )
            approved = self.batch("approve-batch", ids, key="approve-hundred")
            self.assertEqual(verified.status_code, 200, verified.content)
            self.assertEqual(approved.status_code, 200, approved.content)
            verified_results = verified.json()["results"]
            approved_results = approved.json()["results"]
            self.assertEqual([item["application_id"] for item in verified_results], ids)
            self.assertEqual([item["application_id"] for item in approved_results], ids)
            self.assertEqual(
                [item["result"]["linkedin_status"] for item in verified_results],
                ["verified"] * 100,
            )
            self.assertEqual(
                [item["result"]["application"]["approval_source"] for item in approved_results],
                ["linkedin"] * 100,
            )
            # Four more 5-unit calls fit, and the next call is refused.
            for _ in range(4):
                replay = self.batch("approve-batch", ids, key="approve-hundred")
                self.assertEqual(replay.status_code, 200)
                self.assertEqual(replay.json(), approved.json())
            refused = self.batch("approve-batch", ids, key="approve-hundred")
            self.assertEqual(refused.status_code, 429)
            self.assertEqual(refused.json()["error"]["code"], "rate_limited")

        self.assertCountEqual(
            Decision.objects.filter(action__in=["linkedin_verify", "approve_linkedin"]).values_list(
                "application_id", "action"
            ),
            [
                (application.pk, action)
                for application in applications
                for action in ("linkedin_verify", "approve_linkedin")
            ],
        )
        self.assertCountEqual(
            EmailDelivery.objects.filter(template_key="slack-access").values_list(
                "recipient_user_id", flat=True
            ),
            [application.user_id for application in applications],
        )

    def test_batches_report_ineligible_application_between_successes(self):
        first = self.linkedin_application("first")
        ineligible = self.application("staff-approval-denied")
        last = self.linkedin_application("last")
        ids = [str(application.public_id) for application in (first, ineligible, last)]
        verified = self.batch(
            "linkedin-verify-batch",
            ids,
            key="verify-mixed",
            checklist=dict.fromkeys(services.LINKEDIN_CHECKLIST, True),
        )
        approved = self.batch("approve-batch", ids, key="approve-mixed")
        for response, code, message in (
            (verified, "state_conflict", "The LinkedIn evidence is no longer awaiting review."),
            (
                approved,
                "staff_approval_permission_required",
                "Staff approval requires an authorized approver signed in directly.",
            ),
        ):
            self.assertEqual(response.status_code, 200, response.content)
            before, error, after = response.json()["results"]
            self.assertIn("result", before)
            self.assertIn("result", after)
            self.assertEqual(
                error,
                {"application_id": ids[1], "error": {"code": code, "message": message}},
            )

        replay = self.batch("approve-batch", ids, key="approve-mixed")
        self.assertEqual(replay.json(), approved.json())
        conflict = self.batch("approve-batch", ids[::-1], key="approve-mixed")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "idempotency_conflict")
        ineligible.refresh_from_db()
        self.assertEqual(ineligible.state, Application.State.PENDING)
        self.assertEqual(Decision.objects.get(application=ineligible).action, "deny_approve_staff")

    def test_batch_input_boundary_and_scope(self):
        identifier = str(uuid.uuid4())
        for ids in ([], [identifier] * 101):
            response = self.batch("approve-batch", ids, key="invalid-size")
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"]["code"], "invalid_batch")
        response = self.batch("linkedin-verify-batch", [identifier], key="invalid-checklist")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "invalid_linkedin_review")
        response = self.batch("approve-batch", [None, identifier], key="invalid-item")
        self.assertEqual(response.status_code, 200, response.content)
        invalid, missing = response.json()["results"]
        self.assertIsNone(invalid["application_id"])
        self.assertEqual(invalid["error"]["code"], "invalid_identifier")
        self.assertEqual(missing["error"]["code"], "not_found")

        self.use_human_credential(self.staff)  # Only the single review scope.
        response = self.batch("approve-batch", [identifier], key="wrong-scope")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "permission_denied")

    def test_batch_retry_recovers_an_interrupted_request(self):
        first = self.linkedin_application("interrupted-first")
        last = self.linkedin_application("interrupted-last")
        ids = [str(application.public_id) for application in (first, last)]
        checklist = dict.fromkeys(services.LINKEDIN_CHECKLIST, True)
        review = services._review_linkedin_locked

        def interrupt(actor, application, evidence, **fields):
            if application.pk == last.pk:
                raise RuntimeError("Simulated interruption")
            return review(actor, application, evidence, **fields)

        with patch.object(services, "_review_linkedin_locked", side_effect=interrupt):
            with self.assertLogs("management_api.dispatch", level="ERROR"):
                failure = self.batch(
                    "linkedin-verify-batch", ids, key="interrupted", checklist=checklist
                )
        self.assertEqual(failure.status_code, 500)
        self.assertEqual(failure.json()["error"]["code"], "internal_error")
        decisions = Decision.objects.filter(action="linkedin_verify")
        self.assertEqual(list(decisions.values_list("application_id", flat=True)), [first.pk])

        retried = self.batch("linkedin-verify-batch", ids, key="interrupted", checklist=checklist)
        self.assertEqual(retried.status_code, 200, retried.content)
        self.assertEqual(
            [item["result"]["linkedin_status"] for item in retried.json()["results"]],
            ["verified", "verified"],
        )
        self.assertCountEqual(
            decisions.values_list("application_id", flat=True), [first.pk, last.pk]
        )

    def test_capabilities_bind_shared_services_runtime_routes_and_openapi(self):
        services = {
            "slack.applications.list": management_services.list_applications,
            "slack.applications.review": management_services.review_application,
            "slack.applications.linkedin_review": management_services.review_linkedin_evidence,
            "slack.branches.preview": branch_management.branch_preview,
            "slack.branches.suspend": branch_management.branch_suspend,
            "slack.members.slack_status": branch_management.record_slack_status,
            "slack.joins.report": management_services.join_report,
            "slack.destination.status": management_services.destination_status,
            "slack.destination.rotate": management_services.rotate_destination,
        }
        document = generate_document()
        for key, service in services.items():
            capability = CAPABILITY_REGISTRY.require(key)
            self.assertIs(capability.service, service)
            callback = resolve(reverse(capability.studio.route)).func
            self.assertEqual(callback.__module__, "slack_access.studio_views")
            self.assertEqual(
                document["paths"][capability.admin_api.route.removeprefix("/api/v1/admin")][
                    capability.admin_api.method.lower()
                ]["operationId"],
                key,
            )
        self.assertFalse(parity_errors())

    def test_api_and_studio_approve_using_the_same_domain_policy_and_audit(self):
        principal = self.use_human_credential(self.staff)
        api_application = self.application("api-approved")
        html_application = self.application("html-approved")
        response = self.review_api(api_application)
        self.assertEqual(response.status_code, 200, response.content)
        html = self.review_html(html_application)
        self.assertEqual(html.status_code, 302)
        api_application.refresh_from_db()
        html_application.refresh_from_db()
        self.assertEqual(api_application.state, html_application.state)
        self.assertEqual(api_application.approval_source, html_application.approval_source)
        self.assertEqual(api_application.state, Application.State.APPROVED)
        self.assertEqual(api_application.approval_source, "staff")
        self.assertEqual(api_application.approved_by, self.staff)
        self.assertEqual(html_application.approved_by, self.staff)
        self.assertEqual(AuditEvent.objects.filter(action="slack.applications.review").count(), 2)
        self.assertTrue(
            AuditEvent.objects.filter(
                action="slack.applications.review",
                api_principal=principal,
            ).exists()
        )
        self.assertNotIn("Synthetic questionnaire canary", response.content.decode())
        evidence = str(list(AuditEvent.objects.values("metadata", "changes")))
        evidence += str(list(IdempotencyRecord.objects.values("request_hash", "result")))
        self.assertNotIn("Synthetic questionnaire canary", evidence)
        self.assertNotIn("Synthetic workplace", evidence)

    def test_api_explains_approval_denial_and_can_verify_mismatched_evidence(self):
        application = Application.objects.create(user=self.person("mismatched"))
        services.submit_linkedin(
            application.user, post_url="https://www.linkedin.com/posts/synthetic-evidence"
        )
        services.review_linkedin(self.staff, application.pk, outcome="mismatch", issue="private")

        denied = self.review_api(application)
        self.assertEqual(denied.status_code, 403)
        error = denied.json()["error"]
        self.assertEqual(error["code"], "review_denied")
        self.assertEqual(
            error["message"], "A member vouch or verified LinkedIn evidence is required."
        )

        verified = self.api(
            "post",
            f"/api/v1/admin/slack/applications/{application.public_id}/linkedin-review",
            {
                "outcome": "verify",
                "expected_status": "mismatched",
                "checklist": dict.fromkeys(services.LINKEDIN_CHECKLIST, True),
            },
            key="verify-mismatched",
        )
        self.assertEqual(verified.status_code, 200, verified.content)
        self.assertEqual(verified.json()["linkedin_status"], "verified")
        self.assertEqual(verified.json()["issue"], "")
        self.assertEqual(verified.json()["application"]["state"], "pending")
        evidence = LinkedInEvidence.objects.get(application=application)
        self.assertEqual(evidence.post_url, "https://www.linkedin.com/posts/synthetic-evidence")
        self.assertEqual(EmailDelivery.objects.filter(recipient_user=application.user).count(), 1)

        approved = self.review_api(application)
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(approved.json()["application"]["approval_source"], "linkedin")
        self.assertEqual(approved.json()["application"]["state"], "approved")
        self.assertEqual(
            list(
                Decision.objects.filter(application=application, action__startswith="linkedin_")
                .order_by("pk")
                .values_list("action", flat=True)
            ),
            ["linkedin_submit", "linkedin_mismatch", "linkedin_verify"],
        )

    def test_reviewer_api_approves_a_pending_vouch_renewal_once(self):
        applicant = self.person("pending-vouch-renewal")
        application = Application.objects.create(user=applicant)
        services.vouch(self.sponsor.user, application.vouch_key)
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=timezone.now() - timedelta(hours=25)
        )
        pending = services.request_manual_renewal(applicant)
        self.assertTrue(pending.awaiting_manual_renewal)

        response = self.review_api(pending)
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()["application"]
        self.assertEqual(result["state"], Application.State.APPROVED)
        self.assertEqual(result["approval_source"], Application.VOUCH_RENEWAL)
        self.assertEqual(result["sponsor_id"], str(self.sponsor.public_id))
        pending.refresh_from_db()
        self.assertEqual(pending.invite_status(), "active")

        replay = self.review_api(pending)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(
            Decision.objects.filter(application=pending, action="approve_vouch_renewal").count(),
            1,
        )
        self.assertEqual(
            EmailDelivery.objects.filter(purpose="slack-access", recipient_user=applicant).count(),
            2,
        )

    def test_review_replay_and_stale_state_match_for_html_and_api(self):
        self.use_human_credential(self.staff)
        application = self.application("replay")
        first = self.review_api(application)
        self.assertEqual(first.status_code, 200)
        replay = self.review_api(application)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(
            Decision.objects.filter(application=application, action="approve_staff").count(), 1
        )
        # One approval, one invite email, however often the command is replayed.
        self.assertEqual(
            EmailDelivery.objects.filter(
                template_key="slack-access", recipient_user=application.user
            ).count(),
            1,
        )
        stale = self.api(
            "post",
            f"/api/v1/admin/slack/applications/{application.public_id}/review",
            {"action": "reject", "expected_state": "pending"},
            key="stale-state",
        )
        self.assertEqual(stale.status_code, 409)
        html = self.review_html(application, action="reject")
        self.assertEqual(html.status_code, 409)
        conflict = self.review_api(application, action="reject")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "idempotency_conflict")

    def _impersonate_staff_approver(self, approver=None):
        approver = approver or self.staff
        operator = self.person("impersonating-admin", staff=True)
        operator.is_superuser = True
        operator.save(update_fields=["is_superuser"])
        self.studio = authenticated_studio_client(operator)
        response = self.studio.post(reverse("studio_impersonate", args=[approver.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(int(self.studio.session["_auth_user_id"]), approver.pk)
        return operator

    def test_staff_approval_denied_in_impersonated_owner_session(self):
        operator = self._impersonate_staff_approver()
        application = self.application("impersonation-denied")

        response = self.review_html(application)

        self.assertContains(response, "authorized approver signed in directly", status_code=403)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertTrue(
            Decision.objects.filter(
                application=application, actor=operator, action="deny_approve_staff"
            ).exists()
        )

    def test_impersonated_owner_cannot_authorize_cli_credentials(self):
        operator = self._impersonate_staff_approver()
        for route, data in (
            ("community_device_login_page", {"action": "decide"}),
            ("community_device_login_approve", {}),
        ):
            with self.subTest(route=route):
                response = self.studio.post(reverse(route), data)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["error"], "staff_approval_owner_impersonated")
        self.assertEqual(
            AuditEvent.objects.filter(
                action="auth.device_login.approval",
                outcome=AuditEvent.Outcome.DENIED,
                actor=operator,
            ).count(),
            2,
        )

    def test_staff_approval_denied_for_service_and_other_operator_on_both_adapters(self):
        operator = self.person("ordinary-reviewer", staff=True)
        operator.user_permissions.add(*self.permissions)
        self.studio = authenticated_studio_client(operator)
        service_application = self.application("service-denied")
        service_response = self.review_api(service_application)
        human = self.use_human_credential(operator)
        api_application = self.application("human-denied")
        api_response = self.review_api(api_application)
        html_application = self.application("studio-denied")
        html_response = self.review_html(html_application)

        for response, application, actor in (
            (service_response, service_application, None),
            (api_response, api_application, operator),
            (html_response, html_application, operator),
        ):
            with self.subTest(application=application.pk):
                self.assertContains(
                    response, "authorized approver signed in directly", status_code=403
                )
                application.refresh_from_db()
                self.assertEqual(application.state, Application.State.PENDING)
                self.assertEqual(application.approval_source, "")
                self.assertFalse(EmailDelivery.objects.filter(recipient_user=application.user))
                decision = Decision.objects.get(application=application)
                self.assertEqual(decision.action, "deny_approve_staff")
                self.assertEqual(decision.actor, actor)
        for response in (service_response, api_response):
            self.assertEqual(response.json()["error"]["code"], "staff_approval_permission_required")
        denied = AuditEvent.objects.filter(
            action="slack.applications.review", outcome=AuditEvent.Outcome.DENIED
        )
        self.assertCountEqual(
            denied.values_list("api_principal_id", flat=True),
            [self.principal.pk, human.pk, None],
        )

    def test_staff_approval_is_available_to_an_explicitly_delegated_reviewer(self):
        operator = self.person("delegated-reviewer", staff=True)
        approval = Permission.objects.get(
            content_type__app_label="slack_access", codename="approve_on_staff_grounds"
        )
        operator.user_permissions.add(*self.permissions, approval)
        self.use_human_credential(operator)
        legacy_token = self.token
        self.use_human_credential(operator, approval=approval)
        scoped_token = self.token
        legacy = self.application("delegated-reviewer-legacy-credential")
        self.token = legacy_token
        self.assertEqual(self.review_api(legacy).status_code, 403)

        self.token = scoped_token
        application = self.application("delegated-approval")

        self.assertEqual(self.review_api(application).status_code, 200)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approved_by, operator)

        pending = self.application("delegation-revoked")
        operator.user_permissions.remove(approval)
        response = self.api(
            "post",
            f"/api/v1/admin/slack/applications/{pending.public_id}/review",
            {"action": "approve", "expected_state": "pending"},
            key="revoked-delegation",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "staff_approval_permission_required")
        pending.refresh_from_db()
        self.assertEqual(pending.state, Application.State.PENDING)

    def test_impersonated_delegate_cannot_authorize_a_device_or_approve(self):
        operator = self.person("impersonated-delegate", staff=True)
        approval = Permission.objects.get(
            content_type__app_label="slack_access", codename="approve_on_staff_grounds"
        )
        operator.user_permissions.add(*self.permissions, approval)
        self._impersonate_staff_approver(operator)
        application = self.application("impersonated-delegation-denied")

        response = self.studio.post(reverse("community_device_login_approve"), {})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.review_html(application).status_code, 403)
        EmailAddress.objects.filter(user=operator).update(verified=False)
        response = self.studio.post(reverse("community_device_login_approve"), {})
        self.assertEqual(response.status_code, 403)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)

    def test_non_application_command_domain_denial_preserves_the_message(self):
        application = self.application("linkedin-refusal")
        message = "Synthetic domain condition prevents this decision."
        with patch("slack_access.services._lock", side_effect=PermissionDenied(message)):
            response = self.api(
                "post",
                f"/api/v1/admin/slack/applications/{application.public_id}/linkedin-review",
                {"outcome": "mismatch", "issue": "mismatched", "expected_status": "submitted"},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "operation_denied")
        self.assertEqual(response.json()["error"]["message"], message)

    def test_review_without_sponsor_is_denied_by_both_adapters(self):
        application = self.application("no-sponsor")
        application.sponsor = None
        application.save(update_fields=["sponsor"])
        self.assertEqual(self.review_api(application).status_code, 403)
        self.assertEqual(self.review_html(application).status_code, 403)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(
            AuditEvent.objects.filter(
                action="slack.applications.review",
                outcome=AuditEvent.Outcome.DENIED,
            ).count(),
            2,
        )

    def test_list_and_join_report_are_private_bounded_and_have_no_raw_slack_secret(self):
        application = self.application("list")
        url = "/api/v1/admin/slack/applications"
        response = self.api("get", url, {"limit": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["applications"][0]["id"], str(application.public_id))
        self.assertEqual(
            response.json()["applications"][0]["bio"], "Synthetic questionnaire canary"
        )
        html = self.studio.get(reverse("studio:slack-review"))
        self.assertContains(html, "Synthetic questionnaire canary")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertEqual(self.api("get", url, {"limit": 101}).status_code, 400)
        self.assertEqual(self.api("get", url + "?limit=1&limit=2").status_code, 400)
        JoinObservation.objects.create(slack_user_id="UOUTPAR1", classification="outside_flow")
        report = self.api("get", "/api/v1/admin/slack/joins")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json()["joins"][0]["classification"], "outside_flow")
        self.assertNotIn("redirect_digest", report.content.decode())
        self.assertNotIn("vouch_key", report.content.decode())
        self.assertNotIn("join.slack.com", report.content.decode())
        self.assertContains(self.studio.get(reverse("studio:slack-report")), "UOUTPAR1")

    def test_attribution_is_visible_in_studio_and_for_the_requested_uuid(self):
        application = self.application("attribution")
        application.heard_from = "other"
        application.heard_from_other = "A synthetic study group"
        application.save(update_fields=["heard_from", "heard_from_other"])
        self.application("unanswered")
        url = "/api/v1/admin/slack/applications"

        rows = self.api("get", url).json()["applications"]
        self.assertNotIn("heard_from", rows[0])
        rows = self.api("get", url, {"attribution_for": str(application.public_id)}).json()[
            "applications"
        ]
        self.assertEqual(rows[0]["heard_from"], "other")
        self.assertEqual(rows[0]["heard_from_label"], "Other")
        self.assertEqual(rows[0]["heard_from_other"], "A synthetic study group")
        self.assertNotIn("heard_from", rows[1])
        html = self.studio.get(reverse("studio:slack-review"))
        self.assertContains(html, "How did you hear about DataTalks.Club?")
        self.assertContains(html, "A synthetic study group")
        self.assertContains(html, "Unanswered")

    def test_branch_scope_token_rejects_a_changed_branch_or_pending_request(self):
        member = Membership.objects.create(slack_user_id="USCOPE01")
        InvitationEdge.objects.create(voucher=self.sponsor, invitee=member, source="vouch")
        path = "/api/v1/admin/slack/branches/USCOPE01/"
        preview = self.api("get", path).json()
        self.assertEqual(preview["affected_count"], 2)
        payload = {
            "confirmed": True,
            "expected_count": preview["affected_count"],
            "scope_token": preview["scope_token"],
        }
        pending = self.application("pending-scope")
        response = self.api("post", path + "suspend", payload, key="pending-scope-added")
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Membership.objects.filter(banned_at__isnull=False).exists())
        payload["scope_token"] = self.api("get", path).json()["scope_token"]
        pending.state = Application.State.REJECTED
        pending.save(update_fields=["state"])
        self.assertEqual(
            self.api("post", path + "suspend", payload, key="pending-state-changed").status_code,
            409,
        )
        self.assertEqual(
            self.api(
                "post", path + "suspend", {**payload, "scope_token": ""}, key="missing-scope-token"
            ).status_code,
            400,
        )

    def test_missing_scope_revocation_and_explicit_permissions_cannot_be_bypassed(self):
        application = self.application("denied")
        url = "/api/v1/admin/slack/applications"
        self.assertEqual(self.api("get", url, bearer=False).status_code, 401)
        restricted = generate_token()
        APICredential.objects.create(
            principal=self.principal,
            name="Synthetic read-only token",
            prefix=restricted.prefix,
            secret_digest=encode_secret(restricted.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=["slack.applications.list"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.token = restricted.raw
        self.assertEqual(self.review_api(application).status_code, 403)
        self.principal.permissions.clear()
        self.assertEqual(self.api("get", url).status_code, 403)
        self.staff.user_permissions.clear()
        self.assertEqual(self.review_html(application).status_code, 403)
        self.credential.revoked_at = timezone.now()
        self.credential.save(update_fields=["revoked_at"])
        APICredential.objects.filter(prefix=restricted.prefix).update(revoked_at=timezone.now())
        self.assertEqual(self.api("get", url).status_code, 401)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)

    def test_mass_assignment_and_wrong_json_shapes_have_safe_client_errors(self):
        application = self.application("invalid")
        invalid_changes: list[dict[str, Any]] = [
            {"state": "approved"},
            {"action": []},
            {"expected_state": {}},
            {"application_id": str(application.public_id)},
        ]
        for changes in invalid_changes:
            response = self.review_api(application, **changes)
            self.assertEqual(response.status_code, 400, response.content)
        response = self.api(
            "post",
            f"/api/v1/admin/slack/applications/{application.public_id}/review",
            {"action": "approve", "expected_state": "pending"},
            key="",
        )
        self.assertEqual(response.status_code, 400)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)

    def test_human_api_principal_requires_current_staff_status_like_html(self):
        user = self.person("nonstaff-human")
        user.user_permissions.add(*self.permissions)
        principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.HUMAN,
            user=user,
            name="Synthetic human reviewer",
            identity_snapshot=f"user:{user.pk}",
        )
        principal.permissions.add(*self.permissions)
        token = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="Synthetic human token",
            prefix=token.prefix,
            secret_digest=encode_secret(token.secret),
            digest_algorithm="pbkdf2_sha256",
            digest_version=1,
            scopes=["slack.applications.list"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.token = token.raw
        self.assertEqual(self.api("get", "/api/v1/admin/slack/applications").status_code, 403)
        html = authenticated_studio_client(user)
        self.assertEqual(html.get(reverse("studio:slack-review")).status_code, 403)
        user.is_staff = True
        user.save(update_fields=["is_staff"])
        self.assertEqual(self.api("get", "/api/v1/admin/slack/applications").status_code, 200)
        user.is_staff = False
        user.save(update_fields=["is_staff"])
        self.assertEqual(self.api("get", "/api/v1/admin/slack/applications").status_code, 403)

    def test_management_targets_and_foreign_references_are_uuid_only(self):
        application = self.application("uuid-target")
        listed = self.api("get", "/api/v1/admin/slack/applications").json()["applications"][0]
        self.assertEqual(listed["id"], str(application.public_id))
        self.assertEqual(listed["sponsor_id"], str(self.sponsor.public_id))
        self.assertEqual(uuid.UUID(listed["id"]), application.public_id)
        self.assertEqual(
            self.api(
                "post",
                f"/api/v1/admin/slack/applications/{application.pk}/review",
                {"action": "approve", "expected_state": "pending"},
            ).status_code,
            404,
        )
        unknown = self.api(
            "post",
            f"/api/v1/admin/slack/applications/{uuid.uuid4()}/review",
            {"action": "approve", "expected_state": "pending"},
        )
        self.assertEqual(unknown.status_code, 404)
        invalid_html = self.review_html(application, application_id=str(application.pk))
        self.assertEqual(invalid_html.status_code, 400)
        JoinObservation.objects.create(
            slack_user_id="UUUIDRPT", classification="outside_flow", application=application
        )
        report = self.api("get", "/api/v1/admin/slack/joins").json()["joins"][0]
        self.assertEqual(report["application_id"], str(application.public_id))
        self.assertEqual(report["sponsor_id"], str(self.sponsor.public_id))

    def test_destination_is_write_only_through_both_adapters(self):
        canary = "https://join.slack.com/t/synthetic-api/shared_invite/api-canary"
        status = self.api("get", "/api/v1/admin/slack/destination")
        self.assertEqual(status.status_code, 200, status.content)
        self.assertIn(status.json()["source"], {"environment", "missing"})
        rotated = self.api(
            "post", "/api/v1/admin/slack/destination", {"invite_url": canary}, key="rotate-1"
        )
        self.assertEqual(rotated.status_code, 200, rotated.content)
        self.assertEqual(rotated.json()["source"], "studio")
        self.assertIsNone(rotated.json()["rotated_by_id"])
        refused = self.api(
            "post",
            "/api/v1/admin/slack/destination",
            {"invite_url": "https://evil.invalid/t/x"},
            key="rotate-2",
        )
        self.assertEqual(refused.status_code, 400)
        html = self.studio.post(
            reverse("studio:slack-destination-rotate"),
            {"invite_url": canary, "idempotency_key": "html-rotate"},
        )
        self.assertEqual(html.status_code, 200)
        self.assertEqual(InviteDestination.objects.get().rotated_by, self.staff)
        evidence = "".join(
            response.content.decode() for response in (status, rotated, refused, html)
        )
        evidence += str(list(AuditEvent.objects.values("metadata", "changes")))
        evidence += str(list(IdempotencyRecord.objects.values("request_hash", "result")))
        evidence += InviteDestination.objects.get().ciphertext
        self.assertNotIn("api-canary", evidence)
        self.assertNotIn("synthetic-api", evidence)
        self.assertEqual(
            AuditEvent.objects.filter(
                action="slack.destination.rotate", outcome=AuditEvent.Outcome.SUCCEEDED
            ).count(),
            2,
        )
