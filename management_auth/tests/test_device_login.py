from pathlib import Path

from allauth.account.models import EmailAddress
from community_base.studio.impersonation import SESSION_KEY
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.cache import cache
from django.test import TestCase

from management_auth.constants import SLACK_STAFF_APPROVAL_SCOPE
from management_auth.device_login import (
    _SLACK_REVIEW_DEVICE_LABEL,
    DEVICE_LOGIN_SCOPES,
    PRIVACY_CREDENTIAL_LIFETIME,
    PRIVACY_DEVICE_SCOPES,
    SLACK_OPERATOR_SCOPES,
    is_device_login_admin,
)
from management_auth.models import APICredential
from management_auth.tokens import parse_token
from management_registry import CAPABILITY_REGISTRY

_REVIEW_SCOPES = [
    "studio.home.read",
    "slack.applications.list",
    "slack.applications.review",
    "slack.applications.linkedin_review",
    "slack.applications.approve_batch",
    "slack.applications.linkedin_verify_batch",
]


def _permission(app_label, codename):
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


class DeviceLoginTests(TestCase):
    def setUp(self):
        # The anonymous device endpoints keep a per-IP budget in the cache, which
        # is not cleared between tests. Each test starts with a fresh one.
        cache.delete_many(["device-login:start:127.0.0.1", "device-login:poll:127.0.0.1"])
        self.user = get_user_model().objects.create_user(
            username="fixture-reviewer", email="reviewer@example.invalid", is_staff=True
        )
        self.studio = _permission("core", "access_studio")
        self.review = _permission("slack_access", "review_applications")

    def _approve(self, label="Synthetic CLI"):
        grant = self.client.post(
            "/api/auth/device", {"label": label}, content_type="application/json"
        )
        self.assertEqual(grant.status_code, 200)
        self.client.force_login(self.user)
        result = self.client.post(
            "/api/auth/device/approve",
            {"user_code": grant.json()["user_code"], "approve": True},
            content_type="application/json",
        )
        self.assertEqual(result.status_code, 200)
        self.client.logout()
        return grant.json()["device_code"]

    def _poll(self, code):
        return self.client.post(
            "/api/auth/device/token", {"device_code": code}, content_type="application/json"
        )

    def test_device_login_issues_short_lived_privacy_access_only_for_a_verified_grantee(self):
        erase = _permission("accounts", "erase_website_records")
        self.user.user_permissions.add(self.studio, erase)
        self.assertFalse(is_device_login_admin(self.user))
        EmailAddress.objects.create(user=self.user, email=self.user.email, verified=True)

        response = self._poll(self._approve())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        ordinary_token = parse_token(payload["token"])
        privacy_token = parse_token(payload["privacy_token"])
        assert ordinary_token is not None
        assert privacy_token is not None
        credentials = APICredential.objects.filter(principal__user=self.user)
        self.assertEqual(credentials.count(), 2)
        ordinary = credentials.get(prefix=ordinary_token.prefix)
        privacy = credentials.get(prefix=privacy_token.prefix)
        self.assertEqual(ordinary.scopes, ["studio.home.read"])
        self.assertCountEqual(privacy.scopes, PRIVACY_DEVICE_SCOPES)
        self.assertAlmostEqual(
            (privacy.expires_at - privacy.created_at).total_seconds(),
            PRIVACY_CREDENTIAL_LIFETIME.total_seconds(),
            delta=2,
        )
        inspect = "/api/v1/admin/privacy/erasure/inspect"
        body = {"email": "device-audit@example.invalid", "mode": "preview"}
        ordinary_headers = {"Authorization": f"Bearer {payload['token']}"}
        privacy_headers = {"Authorization": f"Bearer {payload['privacy_token']}"}
        self.assertEqual(
            self.client.post(
                inspect, body, content_type="application/json", headers=ordinary_headers
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                inspect, body, content_type="application/json", headers=privacy_headers
            ).status_code,
            200,
        )
        self.user.user_permissions.remove(erase)
        self.assertEqual(
            self.client.post(
                inspect, body, content_type="application/json", headers=privacy_headers
            ).status_code,
            403,
        )

    def test_an_impersonated_privacy_grantee_cannot_authorize_a_device(self):
        self.user.user_permissions.add(self.studio, self.review)
        self.client.force_login(self.user)
        session = self.client.session
        session[SESSION_KEY] = self.user.pk + 1
        session.save()

        response = self.client.post("/api/auth/device/approve", {}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "device_approval_impersonated")

        self.user.user_permissions.add(_permission("accounts", "erase_website_records"))
        response = self.client.post("/api/auth/device/approve", {}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"], "privacy_operator_impersonated")

    def test_slack_only_reviewer_receives_exact_scopes_and_loses_revoked_access(self):
        self.user.user_permissions.add(
            self.studio,
            self.review,
            _permission("slack_access", "ban_members"),
            _permission("courses", "read_course_launch"),
        )
        response = self._poll(self._approve())
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["slack_operator"], True)
        self.assertNotIn("slack_token", response.json())
        credential = APICredential.objects.get(principal__user=self.user)
        self.assertCountEqual(credential.scopes, SLACK_OPERATOR_SCOPES)
        header = {"Authorization": f"Bearer {response.json()['token']}"}
        applications = "/api/v1/admin/slack/applications"
        self.assertEqual(self.client.get("/api/v1/admin/health", headers=header).status_code, 200)
        self.assertEqual(self.client.get(applications, headers=header).status_code, 200)
        self.assertEqual(
            self.client.get("/api/v1/admin/slack/joins", headers=header).status_code, 403
        )
        self.user.user_permissions.remove(self.review)
        self.assertEqual(self.client.get(applications, headers=header).status_code, 403)

    def test_device_login_withholds_staff_approval_scope_until_email_is_verified(self):
        self.user.user_permissions.add(
            self.studio, self.review, _permission("slack_access", "approve_on_staff_grounds")
        )
        response = self._poll(self._approve())
        self.assertEqual(response.status_code, 200)
        credential = APICredential.objects.get(principal__user=self.user)
        self.assertCountEqual(credential.scopes, SLACK_OPERATOR_SCOPES)

    def test_full_operator_gets_both_credentials_from_one_device_approval(self):
        group, _ = Group.objects.get_or_create(name="site_admin")
        for scope in (*DEVICE_LOGIN_SCOPES, *SLACK_OPERATOR_SCOPES):
            permission = CAPABILITY_REGISTRY.require(scope).django_permission.split(".")
            self.user.user_permissions.add(_permission(*permission))
        self.user.user_permissions.add(_permission("slack_access", "approve_on_staff_grounds"))
        EmailAddress.objects.create(user=self.user, email=self.user.email, verified=True)
        self.user.groups.add(group)

        response = self._poll(self._approve())
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertIs(payload["slack_operator"], True)
        credentials = APICredential.objects.filter(principal__user=self.user)
        self.assertEqual(credentials.count(), 2)
        ordinary_token = parse_token(payload["token"])
        slack_token = parse_token(payload["slack_token"])
        assert ordinary_token is not None
        assert slack_token is not None
        ordinary = credentials.get(prefix=ordinary_token.prefix)
        slack = credentials.get(prefix=slack_token.prefix)
        self.assertTrue(set(DEVICE_LOGIN_SCOPES) <= set(ordinary.scopes))
        self.assertIn("compatibility.course_operations", ordinary.scopes)
        self.assertIn("studio.home.read", ordinary.scopes)
        self.assertCountEqual(slack.scopes, (*SLACK_OPERATOR_SCOPES, SLACK_STAFF_APPROVAL_SCOPE))

        for path in (
            "slack/applications",
            "slack/recovery/invites",
            "slack/reconciliation/already-members",
        ):
            with self.subTest(path=path):
                result = self.client.get(
                    f"/api/v1/admin/{path}",
                    {"limit": 1},
                    headers={"Authorization": f"Bearer {payload['slack_token']}"},
                )
                self.assertEqual(result.status_code, 200, result.json())

    def test_reviewer_device_stays_narrow_for_an_approver_with_two_roles(self):
        """The same approver manages course launches and reviews Slack applications."""
        self.user.user_permissions.add(
            self.studio,
            self.review,
            _permission("courses", "manage_course_launch"),
            _permission("courses", "read_course_launch"),
        )
        self.assertEqual(self._poll(self._approve()).status_code, 200)
        ordinary = APICredential.objects.get(principal__user=self.user)
        self.assertIn("courses.launch.read", ordinary.scopes)
        self.assertIn("slack.applications.list", ordinary.scopes)

        response = self._poll(self._approve(_SLACK_REVIEW_DEVICE_LABEL))
        self.assertEqual(response.status_code, 200)
        reviewer = APICredential.objects.exclude(pk=ordinary.pk).get()
        self.assertCountEqual(reviewer.scopes, _REVIEW_SCOPES)

        # Slack review works; the operator scopes of the same account do not.
        header = {"Authorization": f"Bearer {response.json()['token']}"}
        self.assertEqual(self.client.get("/api/v1/admin/health", headers=header).status_code, 200)
        self.assertEqual(
            self.client.get("/api/v1/admin/slack/applications", headers=header).status_code, 200
        )
        for path in (
            "/api/v1/admin/events",
            "/api/v1/admin/course-launch",
            "/api/v1/admin/slack/recovery/invites",
            "/api/v1/admin/slack/reconciliation/already-members",
        ):
            self.assertEqual(self.client.get(path, headers=header).status_code, 403, path)

        # A narrow credential is still the account's: revoking the permission
        # refuses its next request.
        self.user.user_permissions.remove(self.review)
        self.assertEqual(
            self.client.get("/api/v1/admin/slack/applications", headers=header).status_code, 403
        )

    def test_reviewer_device_label_is_exact_and_never_widens(self):
        self.user.user_permissions.add(
            self.studio,
            self.review,
            _permission("courses", "manage_course_launch"),
            _permission("courses", "read_course_launch"),
        )
        self._poll(self._approve(_SLACK_REVIEW_DEVICE_LABEL + "s"))
        # A look-alike label is an ordinary device: both roles are merged.
        lookalike = APICredential.objects.get(principal__user=self.user).scopes
        self.assertIn("courses.launch.read", lookalike)
        self.assertIn("slack.applications.list", lookalike)

    def test_course_operator_cannot_mint_a_reviewer_device(self):
        self.user.user_permissions.add(
            self.studio,
            _permission("courses", "manage_course_launch"),
            _permission("courses", "read_course_launch"),
        )
        response = self._poll(self._approve(_SLACK_REVIEW_DEVICE_LABEL))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "access_denied")
        self.assertIn("approver needs Slack review access", response.json()["error_description"])
        self.assertFalse(APICredential.objects.exists())

    def test_reviewer_permission_revoked_after_approval_cannot_mint_a_reviewer_device(self):
        self.user.user_permissions.add(self.studio, self.review)
        code = self._approve(_SLACK_REVIEW_DEVICE_LABEL)
        self.user.user_permissions.remove(self.review)
        response = self._poll(code)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "access_denied")
        self.assertFalse(APICredential.objects.exists())

    def test_cli_reports_the_server_reviewer_device_label(self):
        """The CLI is installed from this repository; the label selects the credential."""
        source = (Path(settings.BASE_DIR) / "dtc_cli/dtc_cli/commands/slack_auth.py").read_text(
            encoding="utf-8"
        )
        self.assertIn(f'REVIEWER_DEVICE_LABEL = "{_SLACK_REVIEW_DEVICE_LABEL}"', source)

    def test_slack_recovery_device_receives_only_recovery_scopes(self):
        self.user.user_permissions.add(
            self.studio,
            self.review,
            _permission("courses", "manage_course_launch"),
            _permission("courses", "read_course_launch"),
        )
        response = self._poll(self._approve("DTC Slack invite recovery"))
        self.assertEqual(response.status_code, 200)
        credential = APICredential.objects.get(principal__user=self.user)
        self.assertCountEqual(
            credential.scopes,
            ["studio.home.read", "slack.invite_recovery.preview", "slack.invite_recovery.apply"],
        )
        header = {"Authorization": f"Bearer {response.json()['token']}"}
        recovery = "/api/v1/admin/slack/recovery/invites"
        self.assertEqual(self.client.get("/api/v1/admin/health", headers=header).status_code, 200)
        self.assertEqual(self.client.get(recovery, headers=header).status_code, 200)
        missing_application = {
            "application_id": "00000000-0000-4000-8000-000000000001",
            "confirmed": True,
            "scope_token": "0" * 64,
        }
        apply = self.client.post(
            recovery,
            missing_application,
            content_type="application/json",
            headers={**header, "Idempotency-Key": "recovery-device-probe"},
        )
        self.assertEqual(apply.status_code, 404)
        self.assertEqual(apply.json()["error"]["code"], "not_found")
        self.assertEqual(
            self.client.get("/api/v1/admin/slack/applications", headers=header).status_code, 403
        )
        self.user.user_permissions.remove(self.review)
        self.assertEqual(self.client.get(recovery, headers=header).status_code, 403)

    def test_course_operator_cannot_mint_a_slack_recovery_device(self):
        self.user.user_permissions.add(
            self.studio,
            _permission("courses", "manage_course_launch"),
            _permission("courses", "read_course_launch"),
        )
        response = self._poll(self._approve("DTC Slack invite recovery"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "access_denied")
        self.assertFalse(APICredential.objects.exists())

    def test_reviewer_permission_revoked_after_approval_cannot_mint(self):
        self.user.user_permissions.add(self.studio, self.review)
        code = self._approve()
        self.user.user_permissions.remove(self.review)
        response = self._poll(code)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "access_denied")
        self.assertFalse(APICredential.objects.exists())

    def test_reviewer_admission_requires_staff_and_both_explicit_grants(self):
        self.user.is_superuser = True
        self.user.user_permissions.add(self.studio)
        self.assertFalse(is_device_login_admin(self.user))
        self.user.user_permissions.set([self.review])
        self.assertFalse(is_device_login_admin(self.user))
        self.user.user_permissions.add(self.studio)
        self.user.is_staff = False
        self.assertFalse(is_device_login_admin(self.user))
        self.user.is_staff = True
        self.user.is_active = False
        self.assertFalse(is_device_login_admin(self.user))

    def test_course_and_event_operators_keep_their_device_scopes(self):
        for app, manage, read, expected in (
            ("courses", "manage_course_launch", "read_course_launch", "courses.launch.read"),
            ("event_registrants", "manage_events", "view_event_admin", "events.manage.list"),
        ):
            with self.subTest(permission=manage):
                self.user.user_permissions.set([_permission(app, manage), _permission(app, read)])
                response = self._poll(self._approve())
                self.assertEqual(response.status_code, 200)
                scopes = APICredential.objects.latest("created_at").scopes
                self.assertIn(expected, scopes)
                self.assertFalse(any(scope.startswith("slack.") for scope in scopes))
