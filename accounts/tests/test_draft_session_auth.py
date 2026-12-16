"""Autosave authentication reads live session and account data on every POST."""

import uuid
from datetime import timedelta
from typing import Any

from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY
from django.contrib.sessions.models import Session
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.backends import session_member_candidate
from accounts.models import User, UserSession
from accounts_ext.models import IdentityState
from courses.models import Enrollment
from courses.tests.test_module_homework import EmbeddedHomeworkTestCase


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class DraftSessionAuthTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)
        self.session_key = self.client.session.session_key
        self.token = str(uuid.uuid4())

    def save_answer(self, revision: int = 0) -> Any:
        response = self.client.post(
            self.save_url(self.key(self.free_form)),
            {"draft_token": self.token, "revision": str(revision), "answer": str(revision)},
        )
        self.assertIsNone(session_member_candidate.get())
        return response

    def test_confirm_and_homework_share_one_live_session_and_member_read(self) -> None:
        for method, path, needs_profile in (
            (self.client.get, self.homework_page(), True),
            (self.client.post, "/onboarding/confirm/invalid-test-token/", False),
        ):
            with CaptureQueriesContext(connection) as captured:
                result = method(path)
            self.assertEqual(result.wsgi_request.user.pk, self.learner.pk)
            reads = [
                q["sql"]
                for q in captured
                if q["sql"].startswith("SELECT")
                and (
                    'FROM "django_session"' in q["sql"] or '"accounts_user"."password"' in q["sql"]
                )
            ]
            self.assertEqual(len(reads), 1, path)
            self.assertIn('FROM "django_session"', reads[0])
            self.assertIn('FROM "accounts_user"', reads[0])
            # Confirmation loads the intent owner's profile, which can differ
            # from the browser principal. Homework needs the browser profile.
            self.assertEqual('JOIN "courses_learnerprofile"' in reads[0], needs_profile, path)
            self.assertIsNone(session_member_candidate.get())

    def test_homework_rechecks_session_after_revocation(self) -> None:
        self.assertTrue(self.client.get(self.homework_page()).wsgi_request.user.is_authenticated)
        Session.objects.filter(session_key=self.session_key).delete()
        self.assertFalse(self.client.get(self.homework_page()).wsgi_request.user.is_authenticated)

    def test_one_live_auth_read_for_create_and_update(self) -> None:
        for revision in (0, 1):
            with CaptureQueriesContext(connection) as captured:
                result = self.save_answer(revision)
            self.assertEqual(result.status_code, 200)
            # SQLite also anchors the separate enrollment/draft state read on
            # accounts_user. Only the authentication lookup selects the hash.
            reads = [
                q["sql"]
                for q in captured.captured_queries
                if q["sql"].startswith("SELECT")
                and (
                    'FROM "django_session"' in q["sql"] or '"accounts_user"."password"' in q["sql"]
                )
            ]
            self.assertEqual(len(reads), 1)
            self.assertIn('FROM "django_session"', reads[0])
            self.assertIn('FROM "accounts_user"', reads[0])
            self.assertFalse(
                any('FROM "courses_learnerprofile"' in q["sql"] for q in captured.captured_queries)
            )

    def test_mapped_account_is_only_a_hint(self) -> None:
        other = User.objects.create_user(username="other", email="other@example.invalid")
        mapping = UserSession.objects.filter(session_key=self.session_key)
        self.assertEqual(mapping.update(user=other), 1)
        result = self.save_answer()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.wsgi_request.user.pk, self.learner.pk)
        mapping.delete()
        self.assertEqual(self.save_answer(1).status_code, 200)

    def test_missing_session_denied_despite_mapping(self) -> None:
        self.assertEqual(self.save_answer().status_code, 200)
        Session.objects.filter(session_key=self.session_key).delete()
        self.assertEqual(self.save_answer(1).status_code, 401)

    def test_expired_session_denied(self) -> None:
        Session.objects.filter(session_key=self.session_key).update(
            expire_date=timezone.now() - timedelta(seconds=1)
        )
        self.assertEqual(self.save_answer().status_code, 401)

    def test_wrong_hash_denied(self) -> None:
        session = self.client.session
        session[HASH_SESSION_KEY] = "incorrect"
        session.save()
        self.assertEqual(self.save_answer().status_code, 401)

    def test_unknown_backend_denied(self) -> None:
        session = self.client.session
        session[BACKEND_SESSION_KEY] = "not.configured"
        session.save()
        self.assertEqual(self.save_answer().status_code, 401)

    def test_inactive_user_denied_on_next_save(self) -> None:
        self.assertEqual(self.save_answer().status_code, 200)
        User.objects.filter(pk=self.learner.pk).update(is_active=False)
        self.assertEqual(self.save_answer(1).status_code, 401)

    def test_quarantined_user_denied_on_next_save(self) -> None:
        self.assertEqual(self.save_answer().status_code, 200)
        IdentityState.objects.filter(user=self.learner).update(
            identity_state=IdentityState.States.QUARANTINED
        )
        self.assertEqual(self.save_answer(1).status_code, 401)

    def test_tampered_session_data_denied(self) -> None:
        Session.objects.filter(session_key=self.session_key).update(session_data="invalid")
        self.assertEqual(self.save_answer().status_code, 401)

    def test_permissions_are_not_reused_after_revocation(self) -> None:
        User.objects.filter(pk=self.learner.pk).update(is_staff=True)
        self.assertTrue(self.save_answer().wsgi_request.user.is_staff)
        User.objects.filter(pk=self.learner.pk).update(is_staff=False)
        self.assertFalse(self.save_answer(1).wsgi_request.user.is_staff)
