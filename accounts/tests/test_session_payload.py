from datetime import timedelta

from django.contrib.sessions.backends.db import SessionStore as DjangoStore
from django.contrib.sessions.models import Session
from django.test import TestCase
from django.utils import timezone

from accounts.session_store import SessionStore


class SessionPayloadTests(TestCase):
    def test_reads_only_live_payload_and_observes_revocation(self) -> None:
        original = DjangoStore()
        original["state"] = "oauth-state"
        original.save()
        key = original.session_key
        with self.assertNumQueries(1) as captured:
            self.assertEqual(SessionStore(key).load(), {"state": "oauth-state"})
        columns = captured.captured_queries[0]["sql"].lower().split(" from ")[0]
        self.assertIn("session_data", columns)
        self.assertNotIn("expire_date", columns)
        self.assertNotIn("session_key", columns)
        original.delete()
        missing = SessionStore(key)
        self.assertEqual(missing.load(), {})
        self.assertIsNone(missing.session_key)

    def test_expired_and_tampered_payloads_cannot_authenticate(self) -> None:
        store = SessionStore()
        store["_auth_user_id"] = "123"
        store.save()
        row = Session.objects.filter(session_key=store.session_key)
        row.update(session_data="invalid")
        with self.assertLogs("django.security.SuspiciousSession", level="WARNING"):
            self.assertEqual(SessionStore(store.session_key).load(), {})
        row.update(session_data=store.encode(dict(store.items())), expire_date=timezone.now())
        expired = SessionStore(store.session_key)
        self.assertEqual(expired.load(), {})
        self.assertIsNone(expired.session_key)

    def test_cycle_preserves_custom_expiry_and_django_decoding(self) -> None:
        store = SessionStore()
        store["state"] = "original"
        store.save()
        old = store.session_key
        expiry = timezone.now() + timedelta(hours=2)
        store.set_expiry(expiry)
        store.cycle_key()
        store["state"] = "rotated"
        store.save()
        self.assertFalse(Session.objects.filter(session_key=old).exists())
        self.assertEqual(Session.objects.get(session_key=store.session_key).expire_date, expiry)
        self.assertEqual(DjangoStore(store.session_key).load()["state"], "rotated")
