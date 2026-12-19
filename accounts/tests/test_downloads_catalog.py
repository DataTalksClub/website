"""The Resources catalogue and its download UX (intakes 97facc21, a4b29400, 2026-12-10 UX)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import CourseInterestSignup, ResourceDownload
from accounts.services import course_interest, downloads_catalog
from accounts.tests.relay_fixtures import NEWSLETTER_KEY, RELAY_SETTINGS
from accounts.tests.test_course_interest import TRANSPORT, publish, relay
from content.models import ResourcePageSettings
from content.sync_parsers.downloads import worksheet_record
from content.tests.test_download_worksheets import REJECTED, _worksheet
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.learner_profile import LearnerProfile
from courses.models.pending_registration import PendingCourseRegistration

MX = "courses.email_validation.email_domain_has_mx"
DE = "data-engineering-roadmap-tracker"
STANDALONE = "standalone-checklist"
READER = "reader@example.com"
MAILED = "reader@learners.example.org.uk"
PENDING_MAIL = "courses.services.registration_flow._send_pending_mail"
REGISTERED_MAIL = "courses.services.registration_flow.dispatch_registration_created"


class DownloadsBase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch(MX, return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="de-zoomcamp-2027",
            title="Data Engineering Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            current_course=self.cohort,
            is_active=True,
        )
        Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        publish(
            {
                DE: _worksheet(
                    title="Data Engineering Roadmap Tracker",
                    course_slug="de-zoomcamp",
                    category="Data engineering",
                ),
                "ml-zoomcamp-roadmap-tracker": _worksheet(
                    title="ML Zoomcamp Roadmap Tracker",
                    course_slug="ml-zoomcamp",
                    category="Machine learning",
                ),
                STANDALONE: _worksheet(title="Standalone Checklist"),
            }
        )

    def _create_member(
        self,
        *,
        username: str = "member",
        email: str = "member@example.com",
        name: str = "Ada Lovelace",
        country: str = "Germany",
        role: str = CourseRegistration.Role.DATA_ENGINEER,
        newsletter_subscribed: bool = False,
    ):
        user = get_user_model().objects.create_user(
            username=username,
            email=email,
            password="x-unused-123",
            newsletter_subscribed=newsletter_subscribed,
        )
        LearnerProfile.objects.create(
            user=user,
            certificate_name=name,
            country=country,
            registration_role=role,
        )
        return user

    def email_payload(self, **extra) -> dict:
        return {
            "email": READER,
            "newsletter": "",
            "company": "",
            **extra,
        }

    def post(self, slug: str, payload: dict, **headers):
        return self.client.post(f"/resources/{slug}", payload, **headers)


class ParserTests(TestCase):
    def test_page_lead_and_inside_are_optional_website_copy(self) -> None:
        record = worksheet_record(_worksheet(), slug="a", source_path="a")
        self.assertEqual((record["page_lead"], record["inside"]), ("", []))
        record = worksheet_record(
            _worksheet(page_lead=" A lede. ", inside=["One.", "Two."]), slug="a", source_path="a"
        )
        self.assertEqual((record["page_lead"], record["inside"]), ("A lede.", ["One.", "Two."]))
        bad_changes: tuple[dict[str, object], ...] = (
            {"page_lead": "x" * 401},
            {"page_lead": 3},
            {"inside": []},
            {"inside": "x"},
        )
        for bad in bad_changes:
            with self.subTest(bad=bad), self.assertRaises(REJECTED):
                worksheet_record(_worksheet(**bad), slug="a", source_path="a")

    def test_category_is_optional_plain_text(self) -> None:
        self.assertEqual(worksheet_record(_worksheet(), slug="a", source_path="a")["category"], "")
        record = worksheet_record(
            _worksheet(category=" Data engineering "), slug="a", source_path="a"
        )
        self.assertEqual(record["category"], "Data engineering")
        for bad in ({"x": 1}, 3, "x" * 61, ""):
            with self.subTest(bad=bad), self.assertRaises(REJECTED):
                worksheet_record(_worksheet(category=bad), slug="a", source_path="a")


class FlagTests(DownloadsBase):
    @override_settings(DOWNLOADS_CATALOG_ENABLED=False)
    def test_catalogue_and_ungated_routes_are_off_with_the_pdf_gate_on(self) -> None:
        from core.navigation import reset_public_navigation_cache

        reset_public_navigation_cache()
        self.addCleanup(reset_public_navigation_cache)
        token = downloads_catalog.file_token(DE, 1)
        for path in (
            "/resources",
            f"/resources/{DE}",
            f"/resources/{DE}/providers",
            f"/resources/{DE}/file?token={token}",
            f"/resources/{DE}.pdf",
        ):
            with self.subTest(path):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.post(DE, self.email_payload()).status_code, 404)
        self.assertNotIn('href="/resources"', self.client.get("/newsletter").content.decode())
        self.assertNotIn("/resources", self.client.get("/sitemaps/main.xml").content.decode())
        self.assertEqual(self.client.post(f"/resources/{DE}/subscribe").status_code, 404)

    def test_footer_and_sitemap_list_the_catalogue_while_it_is_on(self) -> None:
        self.assertIn('href="/resources"', self.client.get("/newsletter").content.decode())
        sitemap = self.client.get("/sitemaps/main.xml").content.decode()
        for path in ("/resources<", f"/resources/{DE}<", f"/resources/{STANDALONE}<"):
            self.assertIn(f"https://datatalks.club{path}", sitemap)


class IndexTests(DownloadsBase):
    def test_categories_group_the_resources_and_uncategorized_comes_last(self) -> None:
        labels = [category.label for category in downloads_catalog.categories()]
        self.assertEqual(labels, ["Data engineering", "Machine learning", "Other resources"])
        page = self.client.get("/resources").content.decode()
        self.assertIn('<h1 class="page-title">Resources</h1>', page)
        self.assertIn('<link rel="canonical" href="https://datatalks.club/resources">', page)
        self.assertIn(f'href="/resources/{DE}"', page)
        self.assertNotIn("Goes with", page)
        self.assertNotIn(".pdf", page)
        self.assertNotIn("/file?", page)


class PageStructureAndSignedOutTests(DownloadsBase):
    def test_resource_page_structure_hero_preview_toc_howto_and_email_only_form(self) -> None:
        response = self.client.get(f"/resources/{DE}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("public", response["Cache-Control"])
        page = response.content.decode()

        # Hero: title, lede, 4 computed fact pills, Get the PDF CTA, course illustration.
        self.assertIn('<h1 class="page-title">Data Engineering Roadmap Tracker</h1>', page)
        self.assertIn("Printable PDF", page)
        self.assertIn("6 concepts", page)
        self.assertIn("18 checks", page)
        self.assertIn(">Free<", page)
        self.assertIn('href="#get-pdf"', page)
        self.assertIn("course-hero-with-art", page)

        # Preview: real text of first blocks, no cropped preview image.
        self.assertIn("The first two blocks", page)
        self.assertIn("Mini task.", page)
        self.assertNotIn("resource-figure", page)

        # Inside the PDF: counts + numbered TOC of every block title.
        self.assertIn("Inside the PDF", page)
        self.assertIn("resource-toc", page)
        self.assertIn("3 checks, 1 task", page)

        # How to use it: steps from worksheet.
        self.assertIn("Use it like this", page)
        self.assertIn("Step one.", page)

        # Signed-out card: email only (Decision 3) + optional unticked newsletter, no CSRF.
        self.assertIn("data-signup-form", page)
        self.assertIn('name="email"', page)
        self.assertIn('name="newsletter"', page)
        for absent in (
            'name="name"',
            'name="country"',
            'name="role"',
            'name="company_name"',
            'name="enroll"',
        ):
            self.assertNotIn(absent, page)
        newsletter_input = page.split('name="newsletter"')[1].split(">")[0]
        self.assertNotIn("checked", newsletter_input)
        self.assertNotIn("required", newsletter_input)
        self.assertNotIn("csrfmiddlewaretoken", page)
        self.assertIn(f'<link rel="canonical" href="https://datatalks.club/resources/{DE}">', page)

    def test_a_stale_inactive_or_application_cohort_is_never_offered(self) -> None:
        item = downloads_catalog.resource(DE)
        assert item is not None
        self.assertIsNotNone(downloads_catalog.next_cohort_offer(item))
        cases = {
            "started": ("start_date", timezone.localdate() - timedelta(days=1)),
            "finished": ("finished", True),
        }
        for label, (field, value) in cases.items():
            with self.subTest(label):
                original = getattr(self.cohort, field)
                setattr(self.cohort, field, value)
                self.cohort.save()
                self.assertIsNone(downloads_catalog.next_cohort_offer(item))
                setattr(self.cohort, field, original)
                self.cohort.save()
        self.campaign.requires_approval = True
        self.campaign.save()
        self.assertIsNone(downloads_catalog.next_cohort_offer(item))
        self.campaign.requires_approval = False
        self.campaign.is_active = False
        self.campaign.save()
        self.assertIsNone(downloads_catalog.next_cohort_offer(item))

    def test_signed_out_email_only_submit_shows_check_inbox_inline_without_newsletter(self) -> None:
        from accounts.tests.test_course_interest import SEND
        from courses.services import email_verification

        with patch(SEND) as send, self.captureOnCommitCallbacks(execute=True):
            response = self.post(DE, self.email_payload(email=MAILED, newsletter=""))
        self.assertEqual(response.status_code, 200)
        self.assertIn("private", response["Cache-Control"])
        page = response.content.decode()
        self.assertIn("Check your inbox", page)
        self.assertIn(MAILED, page)
        self.assertIn("Use a different email", page)
        self.assertNotIn("/file?token=", page)
        self.assertEqual(send.call_count, 1)

        signup = CourseInterestSignup.objects.get()
        self.assertFalse(signup.newsletter_consent)

        # Confirming the emailed link releases the PDF WITHOUT calling Relay.
        with patch(TRANSPORT) as transport:
            confirmed = self.client.post(
                "/downloads/subscribe/confirm", {"token": send.call_args.args[2]}
            )
        self.assertEqual(confirmed.status_code, 200)
        transport.assert_not_called()
        self.assertTrue(email_verification.is_confirmed(MAILED))
        link = confirmed.content.decode().split(f'href="/resources/{DE}/file?')[1].split('"')[0]
        pdf = self.client.get(f"/resources/{DE}/file?{link}")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")

    @override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
    def test_signed_out_submit_with_newsletter_ticked_subscribes_on_confirm(self) -> None:
        from accounts.tests.test_course_interest import SEND

        with patch(SEND) as send, self.captureOnCommitCallbacks(execute=True):
            response = self.post(DE, self.email_payload(email=MAILED, newsletter="on"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("Check your inbox", response.content.decode())
        signup = CourseInterestSignup.objects.get()
        self.assertTrue(signup.newsletter_consent)

        with patch(TRANSPORT, side_effect=relay()) as transport:
            confirmed = self.client.post(
                "/downloads/subscribe/confirm", {"token": send.call_args.args[2]}
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertTrue(transport.called)
        link = confirmed.content.decode().split(f'href="/resources/{DE}/file?')[1].split('"')[0]
        self.assertEqual(self.client.get(f"/resources/{DE}/file?{link}").status_code, 200)

    def test_signed_out_verified_account_still_gets_the_resource_confirmation_cooldown(
        self,
    ) -> None:
        user = self._create_member(email=MAILED)
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        payload = self.email_payload(email=user.email, newsletter="on")

        with patch("accounts.services.course_interest.send_confirmation_mail") as send:
            with self.captureOnCommitCallbacks(execute=True):
                initial = self.post(DE, payload)
                early = self.post(DE, payload)
            self.assertContains(initial, "Check your inbox")
            self.assertContains(early, "Check your inbox")
            send.assert_called_once()

            signup = CourseInterestSignup.objects.get()
            self.assertIsNone(signup.confirmed_at)
            signup.confirmation_sent_at = timezone.now() - course_interest.CONFIRMATION_COOLDOWN
            signup.save(update_fields=["confirmation_sent_at"])
            # The next request represents one after both the mail and request-rate windows.
            with (
                patch("accounts.services.course_interest._admit"),
                self.captureOnCommitCallbacks(execute=True),
            ):
                delayed = self.post(DE, payload)
            self.assertContains(delayed, "Check your inbox")
            self.assertEqual(send.call_count, 2)

        user.refresh_from_db()
        self.assertFalse(user.newsletter_subscribed)

    def test_the_honeypot_stores_nothing_and_hands_out_no_file(self) -> None:
        response = self.post(DE, self.email_payload(company="Bot Inc"))
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("/file?token=", response.content.decode())
        self.assertFalse(CourseInterestSignup.objects.exists())

    def test_a_rate_limited_address_gets_no_file(self) -> None:
        with patch(
            "accounts.services.course_interest._admit",
            side_effect=course_interest.SignupRefused("rate_limited"),
        ):
            response = self.post(DE, self.email_payload())
        self.assertEqual(response.status_code, 429)
        self.assertNotIn("/file?token=", response.content.decode())

    def test_page_lead_is_the_website_lede_and_the_printed_lead_its_fallback(self) -> None:
        item = downloads_catalog.resource(STANDALONE)
        assert item is not None
        self.assertEqual(item.page_lead, item.lead)
        publish(
            {
                DE: _worksheet(
                    title="Data Engineering Roadmap Tracker",
                    course_slug="de-zoomcamp",
                    page_lead="Know which data engineering skills you still miss.",
                ),
            }
        )
        page = self.client.get(f"/resources/{DE}").content.decode()
        self.assertIn("Know which data engineering skills you still miss.", page)
        self.assertNotIn("A synthetic lead.", page)

    @override_settings(
        ALLOWED_HOSTS=["datatalks.club"],
        NOINDEX=True,
        APEX_CUTOVER_ENABLED=True,
    )
    def test_apex_anonymous_resources_are_edge_cacheable_while_query_and_signed_in_stay_private(
        self,
    ) -> None:
        for path in ("/resources", f"/resources/{DE}"):
            with self.subTest(path=path):
                response = self.client.get(path, HTTP_HOST="datatalks.club", secure=True)
                self.assertEqual(response.status_code, 200)
                directives = [d.strip() for d in response["Cache-Control"].split(",")]
                self.assertNotIn("must-revalidate", directives)
                for directive in (
                    "public",
                    "max-age=0",
                    "s-maxage=3600",
                    "stale-while-revalidate=82800",
                    "stale-if-error=86400",
                ):
                    self.assertIn(directive, directives)
                self.assertFalse(response.cookies)

        query_open = self.client.get(
            f"/resources/{DE}?email=1", HTTP_HOST="datatalks.club", secure=True
        )
        self.assertEqual(query_open.status_code, 200)
        self.assertIn("private", query_open["Cache-Control"])
        self.assertIn("no-store", query_open["Cache-Control"])

        user = self._create_member()
        self.client.force_login(user)
        signed_in = self.client.get(f"/resources/{DE}", HTTP_HOST="datatalks.club", secure=True)
        self.assertEqual(signed_in.status_code, 200)
        self.assertIn("private", signed_in["Cache-Control"])
        self.assertIn("no-store", signed_in["Cache-Control"])


class SignedInMemberDownloadTests(DownloadsBase):
    def test_signed_in_complete_profile_shows_unticked_cohort_and_newsletter_boxes(self) -> None:
        user = self._create_member()
        self.client.force_login(user)

        response = self.client.get(f"/resources/{DE}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("private", response["Cache-Control"])
        page = response.content.decode()
        self.assertIn("You're signed in as member@example.com", page)
        self.assertIn("Add me to the next cohort of Data Engineering Zoomcamp", page)
        self.assertIn("Subscribe to the newsletter", page)
        # Decision 2: cohort checkbox is UNTICKED by default.
        enroll_input = page.split('name="enroll"')[1].split(">")[0]
        newsletter_input = page.split('name="newsletter"')[1].split(">")[0]
        self.assertNotIn("checked", enroll_input)
        self.assertNotIn("checked", newsletter_input)
        self.assertIn(">Get the PDF</button>", page)

    def test_signed_in_click_records_download_starts_immediately_and_shows_in_account(self) -> None:
        user = self._create_member()
        self.client.force_login(user)

        with patch(REGISTERED_MAIL):
            response = self.post(
                DE,
                {"enroll": "on"},
                HTTP_ACCEPT="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "started")
        self.assertIn("/file?token=", payload["file_url"])
        self.assertIn("Your download has started.", payload["html"])
        self.assertIn("Download again", payload["html"])
        self.assertIn("Downloads", payload["html"])
        self.assertIn(
            "registered for the next cohort of Data Engineering Zoomcamp", payload["html"]
        )

        # Recorded in ResourceDownload and CourseRegistration.
        record = ResourceDownload.objects.get(user=user, download_slug=DE)
        self.assertEqual(record.download_count, 1)
        self.assertTrue(
            CourseRegistration.objects.filter(user=user, campaign=self.campaign).exists()
        )

        # File URL works immediately for this signed-in user, 404s for another/anonymous user.
        pdf = self.client.get(payload["file_url"])
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")

        self.client.logout()
        self.assertEqual(self.client.get(payload["file_url"]).status_code, 404)

        # Account Settings shows the Downloads list (Decision 4).
        self.client.force_login(user)
        settings_page = self.client.get(reverse("account_settings")).content.decode()
        self.assertIn('id="downloads"', settings_page)
        self.assertIn("Data Engineering Roadmap Tracker", settings_page)
        self.assertIn("Download PDF", settings_page)

    def test_verified_member_downloads_and_subscribes_without_an_email_link(self) -> None:
        user = self._create_member()
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        # A previous anonymous request for the file alone is not consent.
        self.post(DE, self.email_payload(email=user.email))
        existing = CourseInterestSignup.objects.get()
        self.assertFalse(existing.newsletter_consent)
        self.assertIsNone(existing.confirmed_at)
        self.client.force_login(user)

        with (
            patch("accounts.services.course_interest.send_confirmation_mail") as send,
            patch("accounts.services.newsletter_relay.queue_contacts_job") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.post(
                DE,
                {"newsletter": "on"},
                HTTP_ACCEPT="application/json",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )

        self.assertEqual(response.json()["status"], "started")
        self.assertTrue(response.json()["file_url"])
        existing.refresh_from_db()
        self.assertTrue(existing.newsletter_consent)
        self.assertIsNotNone(existing.confirmed_at)
        send.assert_not_called()
        self.assertEqual(queue.call_args.args[0], course_interest.CONTACTS_HANDLER)

    def test_signed_in_missing_country_asks_only_for_country_and_saves_to_profile(self) -> None:
        user = self._create_member(country="")
        self.client.force_login(user)

        page = self.client.get(f"/resources/{DE}").content.decode()
        self.assertIn("Your profile has no country yet.", page)
        self.assertIn('name="country"', page)
        self.assertNotIn('name="name"', page)
        self.assertNotIn('name="role"', page)
        self.assertIn(">Save and get the PDF</button>", page)

        # Missing country -> 400 validation error.
        bad = self.post(DE, {"country": ""})
        self.assertEqual(bad.status_code, 400)

        # Valid country -> saved to LearnerProfile, download recorded, file ready.
        ok = self.post(DE, {"country": "Germany"})
        self.assertEqual(ok.status_code, 200)
        self.assertIn("Your download has started.", ok.content.decode())
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.country, "Germany")
        self.assertTrue(ResourceDownload.objects.filter(user=user, download_slug=DE).exists())

    def test_repeat_visit_shows_date_download_again_and_cohort_as_link(self) -> None:
        user = self._create_member()
        downloads_catalog.record_download(user, DE)
        self.client.force_login(user)

        page = self.client.get(f"/resources/{DE}").content.decode()
        self.assertIn("You got this PDF on ", page)
        self.assertIn(">Download again</button>", page)
        # Cohort offer is a link, NOT a checkbox.
        self.assertNotIn('name="enroll"', page)
        self.assertIn("Register for the cohort", page)

    def test_oauth_return_with_get_param_starts_download_immediately(self) -> None:
        user = self._create_member()
        self.client.force_login(user)

        response = self.client.get(f"/resources/{DE}?get=1")
        self.assertEqual(response.status_code, 200)
        page = response.content.decode()
        self.assertIn("Your download has started.", page)
        self.assertIn('data-auto-download="true"', page)
        self.assertTrue(ResourceDownload.objects.filter(user=user, download_slug=DE).exists())


class FileTests(DownloadsBase):
    def test_the_file_needs_a_fresh_token_for_that_resource(self) -> None:
        from courses.models.email_verification import EmailVerification

        address = EmailVerification.objects.create(
            email_normalized=READER, confirmed_at=timezone.now()
        )
        token = downloads_catalog.file_token(DE, address.pk)
        other = downloads_catalog.file_token(STANDALONE, address.pk)
        for query in ("", "?token=", "?token=bogus", f"?token={other}"):
            with self.subTest(query):
                self.assertEqual(self.client.get(f"/resources/{DE}/file{query}").status_code, 404)
        self.assertEqual(self.client.get(f"/resources/{DE}/file?token={token}").status_code, 200)

    def test_old_form_reply_links_no_longer_work(self) -> None:
        from django.core import signing

        from courses.models.email_verification import EmailVerification

        address = EmailVerification.objects.create(
            email_normalized=MAILED, confirmed_at=timezone.now()
        )
        old = signing.dumps({"s": DE, "a": address.pk}, salt="dtc.downloads.file.v2", compress=True)
        self.assertEqual(self.client.get(f"/resources/{DE}/file?token={old}").status_code, 404)

    def test_public_pdf_stays_unavailable_while_the_catalogue_is_on(self) -> None:
        response = self.client.get(f"/resources/{DE}.pdf")
        self.assertEqual(response.status_code, 404)

    def test_an_old_file_link_still_needs_its_token(self) -> None:
        from courses.models.email_verification import EmailVerification

        address = EmailVerification.objects.create(
            email_normalized=READER, confirmed_at=timezone.now()
        )
        token = downloads_catalog.file_token(DE, address.pk)
        self.assertEqual(self.client.get(f"/downloads/{DE}/file").status_code, 404)
        self.assertEqual(self.client.get(f"/downloads/{DE}/file?token=x").status_code, 404)
        self.assertEqual(self.client.get(f"/downloads/{DE}/file?token={token}").status_code, 200)


class DownloadRetryReplayTests(DownloadsBase):
    """Pending-registration download confirmation replay and expiry (intake 223bd9d8)."""

    def _download_token(self, pending_mail) -> str:
        from courses.services.registration_flow import start_pending_registration

        with self.captureOnCommitCallbacks(execute=True):
            start_pending_registration(
                self.campaign,
                MAILED,
                {
                    "name": "Reader Person",
                    "country": "Germany",
                    "role": CourseRegistration.Role.DATA_ENGINEER,
                    "accepted_newsletter": True,
                },
                always_send=True,
                download_slug=DE,
            )
        return pending_mail.call_args.args[1]

    def test_confirmed_custom_target_opens_without_a_pdf_download_attribute(self) -> None:
        target = "/events"
        ResourcePageSettings.objects.create(slug=DE, values={"target_url": target})
        with patch(PENDING_MAIL) as pending_mail:
            token = self._download_token(pending_mail)
        path = reverse("registration_pending_confirm", args=[token])
        asked = self.client.get(path)
        self.assertNotContains(asked, "Get the resource")
        with patch(REGISTERED_MAIL):
            done = self.client.post(path)
        self.assertContains(done, "Get the resource")
        self.assertNotContains(done, " download data-registration-download")
        url = done.context["download_url"]
        self.assertNotEqual(url, target)
        self.assertEqual(self.client.get(url)["Location"], target)

    def test_a_completed_link_hands_over_the_file_only_until_it_expires(self) -> None:
        with patch(PENDING_MAIL) as pending_mail:
            token = self._download_token(pending_mail)
        path = reverse("registration_pending_confirm", args=[token])
        with patch(REGISTERED_MAIL):
            self.assertEqual(self.client.post(path).status_code, 200)
        pending = PendingCourseRegistration.objects.get()
        self.assertIsNotNone(pending.completed_at)
        before = self.client.get(path)
        self.assertEqual(before.status_code, 200)
        self.assertIn("/file?token=", before.content.decode())
        PendingCourseRegistration.objects.filter(pk=pending.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        after = self.client.get(path)
        body = after.content.decode()
        self.assertEqual(after.status_code, 410)
        self.assertNotIn("/file?token=", body)
        self.assertNotIn("Download the PDF", body)
        self.assertIn(f'href="/resources/{DE}"', body)

    def test_an_unconfirmed_download_link_past_expiry_offers_the_download_page(self) -> None:
        with patch(PENDING_MAIL) as pending_mail:
            token = self._download_token(pending_mail)
        PendingCourseRegistration.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        path = reverse("registration_pending_confirm", args=[token])
        expired = self.client.post(path)
        self.assertEqual(expired.status_code, 410)
        self.assertIn(f'href="/resources/{DE}"', expired.content.decode())
        self.assertFalse(CourseRegistration.objects.exists())
