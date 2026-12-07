"""The /device page helpers mirror dakit device-code.js and docs/device-login.md."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase

from management_auth.templatetags.device_login_page import (
    device_code_error,
    epoch_ms,
    minutes_ago,
    viewer_timezone,
)


class DeviceCodeErrorTests(SimpleTestCase):
    def test_sentences_match_describe_user_code_error(self):
        cases = {
            "BCDFGH": "Codes have 8 characters. This one has 6.",
            "bcdf-ghjkm": (
                "Codes have 8 characters. This one has 9. Check for an extra character."
            ),
            "AAAA": "Codes don't use the letter “A”. Check the code in your terminal.",
            "BCD0FGHJ": "Codes don't use the digit “0”. Check the code in your terminal.",
            "BCD!FGHJ": "Codes don't use “!”. Check the code in your terminal.",
            "": "Enter the 8-character code shown in your terminal.",
        }
        for raw, sentence in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(device_code_error(raw), sentence)

    def test_well_formed_codes_have_no_error(self):
        for raw in ("BCDF-GHJK", "bcdf ghjk", "bcdf.ghjk", "BCDF–GHJK"):
            with self.subTest(raw=raw):
                self.assertEqual(device_code_error(raw), "")


class DeviceFactsTests(SimpleTestCase):
    def test_viewer_timezone_defaults_to_berlin(self):
        self.assertEqual(viewer_timezone(SimpleNamespace(preferred_timezone="")), "Europe/Berlin")
        self.assertEqual(
            viewer_timezone(SimpleNamespace(preferred_timezone="Not/AZone")), "Europe/Berlin"
        )
        self.assertEqual(
            viewer_timezone(SimpleNamespace(preferred_timezone="Asia/Tokyo")), "Asia/Tokyo"
        )

    def test_minutes_ago(self):
        now = datetime(2026, 12, 7, 20, 10, tzinfo=UTC)
        self.assertEqual(minutes_ago(now - timedelta(seconds=30), now), "just now")
        self.assertEqual(minutes_ago(now - timedelta(minutes=3, seconds=5), now), "3 min ago")
        self.assertEqual(minutes_ago(None, now), "")

    def test_epoch_ms(self):
        self.assertEqual(epoch_ms(datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)), 1000)
        self.assertEqual(epoch_ms(None), 0)
