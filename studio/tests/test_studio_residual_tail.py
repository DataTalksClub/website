"""Residual Studio tail regressions (t4449u follow-up to cc2cd313).

Preserves role/capability semantics while the per-request cost falls:
explicit direct/group grants, immediate revocation, per-session evidence,
expiry, thread/request isolation, throttled activity, and repeat behavior.
"""

from __future__ import annotations

from datetime import timedelta

from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.navigation import can_access_course_studio, can_access_studio
from accounts.studio_sessions import SESSION_REFERENCE_KEY, staff_touch_throttle_seconds
from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from core.models import StaffSession


class StudioResidualGrantTests(TestCase):
    def test_direct_explicit_grant_gives_studio_without_course(self) -> None:
        user = make_studio_user(username="direct-grant")
        perm = Permission.objects.get(content_type__app_label="core", codename="access_studio")
        user.user_permissions.add(perm)
        # Re-read to avoid cached relations.
        user = type(user).objects.get(pk=user.pk)
        self.assertTrue(can_access_studio(user))
        self.assertFalse(can_access_course_studio(user))
        client = authenticated_studio_client(user)
        response = client.get(reverse("studio:home"))
        self.assertEqual(response.status_code, 200)

    def test_group_grants_and_course_roles(self) -> None:
        admin = make_studio_user(username="res-admin", roles=("site_admin",))
        self.assertTrue(can_access_studio(admin))
        self.assertTrue(can_access_course_studio(admin))

        course_op = make_studio_user(username="res-course", roles=("course_operator",))
        self.assertTrue(can_access_studio(course_op))
        self.assertTrue(can_access_course_studio(course_op))

        support = make_studio_user(username="res-support", roles=("support_operator",))
        self.assertTrue(can_access_studio(support))
        self.assertFalse(can_access_course_studio(support))

        nobody = make_studio_user(username="res-nobody")
        self.assertFalse(can_access_studio(nobody))
        self.assertFalse(can_access_course_studio(nobody))
        self.assertEqual(
            authenticated_studio_client(nobody).get(reverse("studio:home")).status_code,
            403,
        )

    def test_revocation_across_requests_is_immediate(self) -> None:
        user = make_studio_user(username="res-revoke", roles=("site_admin",))
        client = authenticated_studio_client(user)
        self.assertEqual(client.get(reverse("studio:home")).status_code, 200)
        session_id = client.session[SESSION_REFERENCE_KEY]
        record = StaffSession.objects.get(id=session_id)
        record.revoked_at = timezone.now()
        record.save(update_fields=("revoked_at",))
        self.assertEqual(client.get(reverse("studio:home")).status_code, 403)

    def test_request_isolation_between_users(self) -> None:
        admin = make_studio_user(username="res-iso-admin", roles=("site_admin",))
        support = make_studio_user(username="res-iso-support", roles=("support_operator",))
        admin_client = authenticated_studio_client(admin)
        support_client = authenticated_studio_client(support)
        self.assertEqual(admin_client.get(reverse("studio:home")).status_code, 200)
        self.assertEqual(support_client.get(reverse("studio:home")).status_code, 200)
        # Each session is bound to its own user; one client's navigation
        # never leaks into the other's request memo.
        self.assertTrue(can_access_course_studio(admin))
        self.assertFalse(can_access_course_studio(support))


class StudioResidualTouchTests(TestCase):
    def test_fresh_repeat_writes_nothing_and_stays_private(self) -> None:
        user = make_studio_user(username="res-touch-fresh", roles=("site_admin",))
        client = authenticated_studio_client(user)
        url = reverse("studio:home")
        self.assertEqual(client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            response = client.get(url)
        self.assertEqual(response.status_code, 200)
        updates = [q for q in ctx if q["sql"].lstrip().upper().startswith("UPDATE")]
        self.assertEqual(updates, [])
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")

    def test_stale_stamp_touches_once_then_goes_quiet(self) -> None:
        user = make_studio_user(username="res-touch-stale", roles=("site_admin",))
        client = authenticated_studio_client(user)
        url = reverse("studio:home")
        self.assertEqual(client.get(url).status_code, 200)
        session_id = client.session[SESSION_REFERENCE_KEY]
        throttle = staff_touch_throttle_seconds()
        stale_at = timezone.now() - timedelta(seconds=throttle + 5)
        StaffSession.objects.filter(id=session_id).update(
            authenticated_at=stale_at - timedelta(seconds=10),
            last_seen_at=stale_at,
        )
        before = StaffSession.objects.get(id=session_id).last_seen_at
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(client.get(url).status_code, 200)
        updates = [q for q in ctx if q["sql"].lstrip().upper().startswith("UPDATE")]
        self.assertEqual(len(updates), 1)
        self.assertIn("core_staffsession", updates[0]["sql"])
        after = StaffSession.objects.get(id=session_id).last_seen_at
        assert before is not None and after is not None
        self.assertGreater(after, before)
        # The just-touched stamp is fresh, so the immediate repeat is quiet.
        with CaptureQueriesContext(connection) as repeat:
            self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual([q for q in repeat if q["sql"].lstrip().upper().startswith("UPDATE")], [])

    def test_revoked_session_is_never_retouched(self) -> None:
        user = make_studio_user(username="res-touch-revoked", roles=("site_admin",))
        client = authenticated_studio_client(user)
        self.assertEqual(client.get(reverse("studio:home")).status_code, 200)
        session_id = client.session[SESSION_REFERENCE_KEY]
        throttle = staff_touch_throttle_seconds()
        stale_at = timezone.now() - timedelta(seconds=throttle + 5)
        StaffSession.objects.filter(id=session_id).update(
            authenticated_at=stale_at - timedelta(seconds=10),
            last_seen_at=stale_at,
            revoked_at=timezone.now(),
        )
        before = StaffSession.objects.get(id=session_id).last_seen_at
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(client.get(reverse("studio:home")).status_code, 403)
        updates = [q for q in ctx if q["sql"].lstrip().upper().startswith("UPDATE")]
        self.assertEqual([q for q in updates if "core_staffsession" in q["sql"].lower()], [])
        self.assertEqual(StaffSession.objects.get(id=session_id).last_seen_at, before)
