"""Verification metadata belongs to one policy call on the same connection."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from core.mail_preflight import current_preflight, remember_preflight, use_preflight
from core.request_cache import bind_request_memo, reset_request_memo


class PreflightTests(SimpleTestCase):
    def setUp(self):
        token = bind_request_memo()
        self.addCleanup(reset_request_memo, token)
        self.user = SimpleNamespace(
            pk=42,
            _state=SimpleNamespace(db="replica"),
            _mail_version=17,
            _mail_dry_run={"value_type": "boolean", "value": False},
        )
        remember_preflight(self.user, "verify")

    def test_consumed_once_on_same_alias_before_write(self):
        self.assertIsNone(current_preflight("replica"))
        with use_preflight(self.user, "verify"):
            self.assertIsNone(current_preflight("default"))
            snapshot = current_preflight("replica")
            assert snapshot is not None
            self.assertEqual(snapshot.version, 17)
            with patch("core.mail_preflight.request_has_written", return_value=True):
                self.assertIsNone(current_preflight("replica"))
        with use_preflight(self.user, "verify"):
            self.assertIsNone(current_preflight("replica"))

    def test_no_reuse_across_requests_members_or_purposes(self):
        for member, purpose in ((self.user, "another"), (SimpleNamespace(pk=99), "verify")):
            with use_preflight(member, purpose):
                self.assertIsNone(current_preflight("replica"))
        other = bind_request_memo()
        try:
            with use_preflight(self.user, "verify"):
                self.assertIsNone(current_preflight("replica"))
        finally:
            reset_request_memo(other)
