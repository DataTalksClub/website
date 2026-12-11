from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase

from management_auth.device_login import is_device_login_admin
from management_auth.models import APICredential


def _permission(app_label, codename):
    return Permission.objects.get(content_type__app_label=app_label, codename=codename)


class DeviceLoginTests(TestCase):
    def setUp(self):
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

    def test_slack_only_reviewer_receives_exact_scopes_and_loses_revoked_access(self):
        self.user.user_permissions.add(
            self.studio,
            self.review,
            _permission("slack_access", "ban_members"),
            _permission("courses", "read_course_launch"),
        )
        response = self._poll(self._approve())
        self.assertEqual(response.status_code, 200)
        credential = APICredential.objects.get(principal__user=self.user)
        self.assertCountEqual(
            credential.scopes,
            [
                "studio.home.read",
                "slack.applications.list",
                "slack.applications.review",
                "slack.applications.linkedin_review",
            ],
        )
        header = {"Authorization": f"Bearer {response.json()['token']}"}
        applications = "/api/v1/admin/slack/applications"
        self.assertEqual(self.client.get("/api/v1/admin/health", headers=header).status_code, 200)
        self.assertEqual(self.client.get(applications, headers=header).status_code, 200)
        self.assertEqual(
            self.client.get("/api/v1/admin/slack/joins", headers=header).status_code, 403
        )
        self.user.user_permissions.remove(self.review)
        self.assertEqual(self.client.get(applications, headers=header).status_code, 403)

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
