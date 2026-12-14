"""The Academy page-view counter and the report DataOps reads."""

from __future__ import annotations

import json
from datetime import date

from django.test import TestCase
from django.utils import timezone

from academy.models import AcademyPageview, AcademySignup
from academy.report import AcademyReportError, academy_report

ORIGIN = "http://testserver"
URL = "/academy/api/pageview"
UA = "Mozilla/5.0 (X11; Linux x86_64) Firefox/130.0"


class PageviewBeaconTests(TestCase):
    def beacon(self, body, *, origin: str | None = ORIGIN, ua: str = UA):
        headers = {"HTTP_ORIGIN": origin} if origin else {}
        return self.client.post(
            URL, json.dumps(body), content_type="application/json", HTTP_USER_AGENT=ua, **headers
        )

    def test_a_view_adds_one_to_the_daily_counter_per_page_and_campaign(self) -> None:
        body = {"page": "/ai-engineering/", "utm_source": "newsletter", "utm_medium": "email"}
        for _ in range(2):
            response = self.beacon(body)
            self.assertEqual(response.status_code, 204)
            self.assertEqual(response["Cache-Control"], "private, no-store")
        self.beacon({"page": "/ai-engineering/"})
        rows = {
            (r.utm_source, r.utm_medium, r.utm_campaign, r.utm_content): r.count
            for r in AcademyPageview.objects.filter(page="/ai-engineering/")
        }
        self.assertEqual(rows, {("newsletter", "email", "-", "-"): 2, ("-", "-", "-", "-"): 1})
        self.assertEqual(AcademyPageview.objects.first().day, timezone.now().date())

    def test_nothing_identifying_is_set_or_stored(self) -> None:
        response = self.beacon({"page": "/", "email": "reader@example.invalid"})
        self.assertNotIn("Set-Cookie", response)
        self.assertEqual(AcademyPageview.objects.get().page, "/")
        self.assertNotIn("reader@example.invalid", repr(list(AcademyPageview.objects.values())))

    def test_bots_bad_pages_and_foreign_origins_count_nothing(self) -> None:
        self.assertEqual(self.beacon({"page": "/"}, ua="Googlebot/2.1").status_code, 204)
        self.assertEqual(self.beacon({"page": "/Bad Page"}).status_code, 400)
        self.assertEqual(self.beacon({"page": "/"}, origin="https://evil.invalid").status_code, 403)
        self.assertEqual(self.beacon({"page": "/"}, origin=None).status_code, 403)
        self.assertEqual(AcademyPageview.objects.count(), 0)

    def test_the_get_method_is_refused(self) -> None:
        self.assertEqual(self.client.get(URL).status_code, 405)


class AcademyReportTests(TestCase):
    def test_counts_by_day_and_never_an_address(self) -> None:
        AcademyPageview.objects.create(day=date(2026, 12, 8), page="/", count=3)
        AcademyPageview.objects.create(day=date(2026, 12, 9), page="/ai-engineering/", count=5)
        AcademySignup.objects.create(
            kind="waitlist",
            program="ai-engineering",
            original_email="x@example.invalid",
            normalized_email="x@example.invalid",
            is_test=True,
        )
        report = academy_report({"from": "2026-12-09"})
        self.assertEqual([r["date"] for r in report["pageviews"]], ["2026-12-09"])
        self.assertEqual(report["signups"][0]["signups"], 1)
        self.assertTrue(report["signups"][0]["is_test"])
        self.assertNotIn("example.invalid", json.dumps(report))
        with self.assertRaises(AcademyReportError):
            academy_report({"to": "yesterday"})
