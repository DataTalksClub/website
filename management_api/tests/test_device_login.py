"""Device login on the management credential surface."""

import json
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase

from management_auth.device_login import (
    COURSE_PAGE_SCOPES,
    LAUNCH_SCOPES,
    is_device_login_admin,
)

User = get_user_model()

_LAUNCH_PERMISSIONS = (
    "read_course_launch",
    "manage_course_launch",
    "send_course_launch",
)


def make_user(email, *, launch=False):
    user = User.objects.create_user(username=email, email=email)
    if launch:
        permissions = Permission.objects.filter(
            content_type__app_label="courses", codename__in=_LAUNCH_PERMISSIONS
        )
        assert permissions.count() == 3, "launch permissions are missing"
        user.user_permissions.add(*permissions)
    return user


class DeviceLoginAdminCheckTests(TestCase):
    def test_launch_manager_is_admin_plain_user_is_not(self):
        manager = make_user("manager@example.com", launch=True)
        member = make_user("member@example.com")
        self.assertTrue(is_device_login_admin(manager))
        self.assertFalse(is_device_login_admin(member))

    def test_inactive_manager_is_not_admin(self):
        manager = make_user("former@example.com", launch=True)
        manager.is_active = False
        manager.save(update_fields=("is_active",))
        self.assertFalse(is_device_login_admin(manager))


class DeviceLoginFlowTests(TestCase):
    manager: Any
    member: Any

    @classmethod
    def setUpTestData(cls):
        cls.manager = make_user("device-manager@example.com", launch=True)
        cls.member = make_user("device-member@example.com")

    def _start(self):
        response = self.client.post(
            "/api/auth/device",
            data=json.dumps({"label": "agent@box"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _poll(self, device_code):
        from community_base.device_login.codes import sha256_hex
        from community_base.device_login.models import DeviceGrant

        DeviceGrant.objects.filter(device_code_hash=sha256_hex(device_code)).update(
            last_poll_at=None
        )
        return self.client.post(
            "/api/auth/device/token",
            data=json.dumps({"device_code": device_code}),
            content_type="application/json",
        )

    def _approve(self, user_code, approve=True):
        return self.client.post(
            "/api/auth/device/approve",
            data=json.dumps({"user_code": user_code, "approve": approve}),
            content_type="application/json",
        )

    def test_full_flow_mints_credential_usable_on_the_launch_api(self):
        offer = self._start()
        self.client.force_login(self.manager)
        approved = self._approve(offer["user_code"])
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["status"], "approved")

        token_response = self._poll(offer["device_code"])
        self.assertEqual(token_response.status_code, 200)
        credential = token_response.json()
        self.assertIn("token", credential)
        self.assertEqual(set(credential["user"]), {"email", "name"})

        identity = self.client.get(
            "/api/v1/admin/course-launch?resource=identity",
            HTTP_AUTHORIZATION=f"Bearer {credential['token']}",
        )
        self.assertEqual(identity.status_code, 200)
        # A launch manager also edits the course page's own data (`dtc courses instructors`).
        self.assertEqual(identity.json()["scopes"], sorted((*LAUNCH_SCOPES, *COURSE_PAGE_SCOPES)))

        from core.models import AuditEvent

        audit_event = AuditEvent.objects.filter(
            action="management.credential.created",
            target_type="management.credential",
        ).first()
        self.assertIsNotNone(audit_event)
        self.assertEqual(audit_event.actor_id, self.manager.pk)
        self.assertEqual(audit_event.outcome, AuditEvent.Outcome.SUCCEEDED)
        self.assertEqual(audit_event.metadata.get("source"), "device_login")

        again = self._poll(offer["device_code"])
        self.assertEqual(again.json()["error"], "expired_token")

    def test_non_admin_approval_is_refused_and_mints_nothing(self):
        offer = self._start()
        self.client.force_login(self.member)
        refused = self._approve(offer["user_code"])
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["error"], "admin_only")

        from core.models import AuditEvent

        self.assertFalse(
            AuditEvent.objects.filter(
                action="management.credential.created",
                target_type="management.credential",
            ).exists()
        )

        pending = self._poll(offer["device_code"])
        self.assertEqual(pending.json()["error"], "authorization_pending")

        self.client.force_login(self.manager)
        self.assertEqual(self._approve(offer["user_code"]).status_code, 200)
        self.assertEqual(self._poll(offer["device_code"]).status_code, 200)

    def test_unknown_bearer_stays_unauthorized(self):
        response = self.client.get(
            "/api/v1/admin/course-launch?resource=identity",
            HTTP_AUTHORIZATION="Bearer synthetic-invalid",
        )
        self.assertEqual(response.status_code, 401)

    def test_verification_page_renders_review_for_manager(self):
        offer = self._start()
        self.client.force_login(self.manager)
        response = self.client.get(f"/device?code={offer['user_code']}")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Authorize this device?")

    def test_verification_page_is_standalone_dakit_shell(self):
        # dakit device-login §2 (designer review 0b2ae348 F1-F4): one bar with
        # the site wordmark and identity line; no site header, nav, footer or
        # analytics consent sheet, and no package "Community Base" brand.
        self.client.force_login(self.manager)
        response = self.client.get("/device")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual(html.count("<header"), 1)
        self.assertIn('class="dk-auth-page__brand" href="/">DataTalks.Club</a>', html)
        self.assertIn("device-manager@example.com", html)
        self.assertNotIn("Community Base", html)
        self.assertNotIn("<footer", html)
        self.assertNotIn("site-navigation", html)
        self.assertNotIn("analytics_preferences", html)
        self.assertNotIn("course-platform-tailwind", html)
        self.assertIn("community_base/device_login/dakit.css", html)
        self.assertIn('<meta name="robots" content="noindex, nofollow">', html)

    def test_verification_page_follows_the_viewer_dark_mode(self):
        from courses.models.learner_profile import ensure_learner_profile

        profile = ensure_learner_profile(self.manager)
        profile.dark_mode = True
        profile.save()
        self.client.force_login(self.manager)
        self.assertContains(self.client.get("/device"), 'data-theme="dark"')

    def test_malformed_code_shows_one_sentence_under_the_field(self):
        # dakit §4.1 (review F5): no duplicate danger callout.
        self.client.force_login(self.manager)
        response = self.client.get("/device?code=BCDF")
        html = response.content.decode()
        sentence = "Codes have 8 characters. This one has 4."
        self.assertEqual(html.count(sentence), 1)
        self.assertNotIn("dk-callout--danger", html)
        self.assertNotIn("Enter the 8-character code shown by the CLI.", html)
        self.assertIn('id="code-error" role="alert" >' + sentence, html)

    def test_unknown_code_shows_code_not_found_with_one_recovery_action(self):
        self.client.force_login(self.manager)
        response = self.client.get("/device?code=BCDF-GHJK")
        html = response.content.decode()
        self.assertIn("Code not found", html)
        self.assertEqual(html.count("This code is wrong, expired, or already used."), 1)
        self.assertIn('href="/device">Enter another code</a>', html)
        self.assertNotIn("That code is not waiting for confirmation.", html)
        self.assertNotIn('id="device-user-code"', html)

    def test_review_facts_use_viewer_zone_relative_start_and_countdown(self):
        # dakit §4.2 (review F6).
        from datetime import UTC, datetime, timedelta

        from community_base.device_login.codes import normalize_user_code, sha256_hex
        from community_base.device_login.models import DeviceGrant
        from django.utils import timezone

        offer = self._start()
        started = datetime(2026, 12, 7, 20, 5, tzinfo=UTC)
        DeviceGrant.objects.filter(
            user_code_hash=sha256_hex(normalize_user_code(offer["user_code"]) or "")
        ).update(created_at=started, expires_at=timezone.now() + timedelta(minutes=7))
        self.manager.preferred_timezone = "America/New_York"
        self.manager.save(update_fields=("preferred_timezone",))
        self.client.force_login(self.manager)
        html = self.client.get(f"/device?code={offer['user_code']}").content.decode()
        self.assertIn(">15:05</time> · ", html)
        self.assertRegex(html, r"</time> · \d+ min ago</dd>")
        self.assertIn("<dt>Expires in</dt>", html)
        self.assertRegex(html, r'id="expires" data-expires-ms="\d+" data-now-ms="\d+"')
        self.assertIn("for 30 days, until you sign it out", html)

    def test_verification_page_requires_login(self):
        response = self.client.get("/device")
        self.assertEqual(response.status_code, 302)

    def test_course_operator_device_login_mints_course_operations_scope(self):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.studio_roles import set_single_studio_role
        from courses.models import Cohort, Homework, HomeworkState
        from management_auth.services import COMPATIBILITY_COURSE_OPERATIONS_SCOPE

        operator = User.objects.create_user(
            username="course-op-device@example.com",
            email="course-op-device@example.com",
            is_staff=True,
        )
        set_single_studio_role(operator, "course_operator")

        offer = self._start()
        self.client.force_login(operator)
        approved = self._approve(offer["user_code"])
        self.assertEqual(approved.status_code, 200)

        token_response = self._poll(offer["device_code"])
        self.assertEqual(token_response.status_code, 200)
        token = token_response.json()["token"]

        identity = self.client.get(
            "/api/v1/admin/course-launch?resource=identity",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(identity.status_code, 200)
        self.assertIn(COMPATIBILITY_COURSE_OPERATIONS_SCOPE, identity.json()["scopes"])

        cohort = Cohort.objects.create(
            title="Device Ops Course",
            slug="device-ops-course",
            description="Test",
        )
        homework = Homework.objects.create(
            course=cohort,
            slug="hw1",
            title="HW 1",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.CLOSED.value,
        )
        patch_response = self.client.patch(
            f"/api/courses/{cohort.slug}/homeworks/by-slug/{homework.slug}/",
            data=json.dumps({"state": "OP"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(patch_response.status_code, 200)
        homework.refresh_from_db()
        self.assertEqual(homework.state, HomeworkState.OPEN.value)
