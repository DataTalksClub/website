from datetime import UTC, datetime, timedelta
from io import StringIO

from allauth.account.models import EmailAddress
from django.core.management import call_command
from django.test import Client, override_settings
from django.utils import timezone

from accounts.models import RegistrationResourceCount
from accounts.tests.test_course_interest import publish
from content.tests.test_download_worksheets import _worksheet
from courses.models import CourseRegistration
from courses.tests.test_registration_flow import RegistrationFlowBase
from courses.views.registration_panel import FLASH_COOKIE

SLUG = "data-engineering-roadmap-tracker"


@override_settings(DOWNLOADS_CATALOG_ENABLED=True, REGISTRATION_ON_COURSE_PAGE=True)
class RegistrationResourceTests(RegistrationFlowBase):
    def setUp(self):
        super().setUp()
        publish({SLUG: _worksheet(title="Data Engineering Roadmap Tracker")})

    def totals(self):
        return dict(RegistrationResourceCount.objects.values_list("metric", "total"))

    def test_confirmed_signup_renders_card_and_counts_click_and_pdf_separately(self):
        user = self.member(newsletter_subscribed=True)
        self.client.force_login(user)
        self.assertNotContains(self.client.get(self.page), "data-registration-resource")

        response = self.client.post(self.action, {"page": self.page}, follow=True)
        self.assertEqual(response.context["registration_state"], "done")
        self.assertEqual(response.content.count(b" data-registration-resource "), 1)
        self.assertIn("private", response.headers["Cache-Control"])
        click_url = response.context["registration_resource_offer"]["url"]
        self.assertEqual(self.totals(), {"view": 1})
        self.client.cookies.pop(FLASH_COOKIE, None)
        self.assertNotContains(self.client.get(self.page), "data-registration-resource")

        self.assertEqual(Client().get(click_url).status_code, 404)
        click = self.client.get(click_url)
        self.assertEqual(click.status_code, 302)
        self.assertIn("no-store", click.headers["Cache-Control"])
        self.assertEqual(self.totals(), {"view": 1, "click": 1})

        pdf_url = click.headers["Location"]
        self.assertEqual(self.client.head(pdf_url).status_code, 200)
        self.assertEqual(self.totals(), {"view": 1, "click": 1})
        pdf = self.client.get(pdf_url)
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.headers["Content-Type"], "application/pdf")
        self.assertEqual(pdf.headers["Content-Disposition"], f'attachment; filename="{SLUG}.pdf"')
        self.assertTrue(pdf.content.startswith(b"%PDF-"))
        self.assertEqual(self.totals(), {"view": 1, "click": 1, "download": 1})

        day = timezone.now().astimezone(UTC).date().isoformat()
        report = StringIO()
        call_command(
            "registration_resource_totals", since=datetime.fromisoformat(day).date(), stdout=report
        )
        self.assertIn("Confirmed registrations: 1", report.getvalue())
        self.assertEqual(report.getvalue().count("Per 1,000 registrations: 1,000.00"), 3)

    def test_private_course_onboarding_result_has_one_card(self):
        account = self.member()
        EmailAddress.objects.filter(user=account).update(verified=False)
        verification_path = self.visitor_signup(
            self.client, self.new_visitor_payload(email=account.email)
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(verification_path, follow=True)
        self.assertEqual(response.context["intent"].action, "course")
        self.assertEqual(response.content.count(b" data-registration-resource "), 1)
        self.assertEqual(Client().get(response.wsgi_request.path).status_code, 404)
        self.assertEqual(self.totals(), {"view": 1})
        self.assertNotContains(self.client.get(self.page), "data-registration-resource")

    def test_report_filters_utc_days_and_uses_confirmation_time(self):
        selected = datetime(2026, 12, 21, 0, 0, tzinfo=UTC)
        for i, confirmed in enumerate((selected, selected + timedelta(days=1), None)):
            CourseRegistration.objects.create(
                campaign=self.campaign,
                email=f"fixture-{i}@example.com",
                email_confirmed=confirmed is not None,
                email_confirmation_confirmed_at=confirmed,
            )
        RegistrationResourceCount.objects.create(
            day=selected.date(), resource_slug=SLUG, metric="view", total=2
        )
        RegistrationResourceCount.objects.create(
            day=(selected + timedelta(days=1)).date(), resource_slug=SLUG, metric="view"
        )
        report = StringIO()
        call_command(
            "registration_resource_totals",
            since=selected.date(),
            through=selected.date(),
            stdout=report,
        )
        self.assertIn("Confirmed registrations: 1", report.getvalue())
        self.assertIn("Card views: 2    Per 1,000 registrations: 2,000.00", report.getvalue())
        self.assertIn("PDF downloads: 0    Per 1,000 registrations: 0.00", report.getvalue())
